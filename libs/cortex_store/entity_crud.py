"""Entity CRUD impls extracted from routes/entities.py.

Holds the ``_*_impl`` functions for entity persistence. The HTTP route
handlers in ``routes/entities.py`` are thin wrappers that call into this
module; the dispatch ops in ``dispatch_ops/ops_entities.py`` import the
impls directly.

Workflow-state schema, validation, and todo-closure-gap emission live in
``workflow_state.py`` (split per SLOC waiver assertion 8521 on
``spec:cortex-v2.4``).
"""

from __future__ import annotations

import datetime
import json
import re
import sqlite3
from collections.abc import Callable

from fastapi import HTTPException, status
from pydantic import ValidationError
from universal_logging import get_logger

from .attributes_coerce import entity_payload_validation_exception
from .card import get_entity_card
from .confidence_field import DISCOVERABLE_SKILL_LIFECYCLE, confidence_field
from .db import cortex_conn, decode_row, json_encode
from .db import query as db_query
from .entity_aliases import sync_entity_aliases
from .entity_discover import mint_entity_create_aliases
from .entity_exhibit_lint import (
    enforce_exhibit_belongs_to,
    insert_exhibit_belongs_to_relationship,
)
from .entity_id_mint import (
    check_duplicate_name,
    is_minted_type,
    mint_entity_id,
    reject_minted_type_id_supplied,
)
from .entity_id_norm import canonicalize_entity_id
from .entity_read import get_entity_impl
from .entity_source_uri_write import normalize_create_write, normalize_update_write
from .event_publisher import (
    cortex_entity_id_minted,
    cortex_entity_name_changed,
    cortex_entity_source_changed,
)
from .models import (
    EntityCreate,
    EntityDetail,
    EntitySummary,
    EntityUpdate,
)
from .seat_applicability import (
    canonical_seat_or_422,
    validate_applicable_agents,
    validate_capabilities_required,
    validate_scope,
)
from .status_trait_read import (
    apply_option_c_read_projection,
    entity_has_trait_columns,
    prior_confidence_corrupt,
    project_status_field_value,
)
from .status_trait_write import (
    redirect_status_update_to_traits,
    resolve_birth_traits,
    trait_insert_extras,
)
from .trait_vocabulary import NON_LIVE_LIFECYCLE
from .type_schemas import (
    validate_distilled_attributes,
    validate_required_attributes,
    validate_surface_visibility,
)
from .type_taxonomy import CATEGORY_SPECIES, category_species
from .workflow_state import (
    emit_todo_done_side_effects,
    enforce_live_verify_on_done,
    reject_workflow_state_attribute_copy,
    validate_workflow_state,
    workflow_schema,
)

logger = get_logger("cortex-api.entity_crud")

# Mirror of _COHERENCE_RULES keys in dispatch_ops/_detectors/workflow_coherence.py.
# A workflow-typed entity whose status='confirmed' carries adopted/canonical
# semantics is born PROVISIONAL so its birth state (provisional+initial_state)
# is coherent; adoption advances both axes together via entity_update.
# ∀ type ∈ _PROVISIONAL_BIRTH_TYPES: birth default = "provisional" (not "confirmed").
# Widen this set only after a dependency check scoped to the candidate type.
_PROVISIONAL_BIRTH_TYPES = frozenset({"decision"})

# Fork D (G1, thread 1173): the confidence axis is DERIVED from backing
# assertions, not hand-set. Birth default flips confirmed→unsubstantiated and
# hand-set confidence-axis writes are frozen (ignored, not rejected, to avoid
# 422-ing the many existing callers that still pass status='confirmed'). The
# lifecycle axis remains caller-settable. ``_CONFIDENCE_AXIS_STATUS`` is kept
# local to dodge a circular import with dispatch_ops._shared (which imports
# this module's impls); ``_LIFECYCLE_AXIS_STATUS`` sources the non-live set from
# the trait_vocabulary leaf (no cycle — trait_vocabulary imports nothing internal).
_CONFIDENCE_AXIS_STATUS = frozenset({"unsubstantiated", "confirmed", "provisional"})
_LIFECYCLE_AXIS_STATUS = NON_LIVE_LIFECYCLE
# Full valid status enum (mirrors models.EntityStatus). A caller-supplied status
# outside this set must be rejected at the write path: writing it corrupts the
# row so the EntityDetail read-back 500s and the row becomes unrepairable.
_VALID_ENTITY_STATUS = _CONFIDENCE_AXIS_STATUS | _LIFECYCLE_AXIS_STATUS

ENTITY_JSON_FIELDS = frozenset({"aliases", "attributes"})


def _enforce_role_entity_lint(
    *,
    entity_id: str,
    entity_type: str,
    name: str,
    description: str | None,
    attributes: object,
) -> None:
    """Reject role entities whose free-text fields fail self-concept lint (R1–R3)."""
    if entity_type != "role":
        return
    from role_lint import RoleLintError, lint_role_payload

    attrs = attributes if isinstance(attributes, dict) else {}
    payload: dict[str, object] = {
        "id": entity_id,
        "type": entity_type,
        "name": name,
        "description": description or "",
        "attributes": attrs,
    }
    try:
        lint_role_payload(payload)
    except RoleLintError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail={
                "error": "role_lint_rejected",
                "message": str(exc),
                "violations": [
                    {
                        "field_path": v.field_path,
                        "rule_class": v.rule_class,
                        "matched_fragment": v.matched_fragment,
                    }
                    for v in exc.violations
                ],
            },
        ) from exc


JSON_COLUMNS = frozenset({"aliases", "attributes"})

# Base columns selectable directly; everything else resolves from the
# attributes JSON blob via json_extract. `id` is always projected.
_PROJECTABLE_COLUMNS = frozenset(
    {
        "id",
        "type",
        "name",
        "description",
        "workflow_state",
        "content_hash",
        "created_at",
        "source_uri",
    }
)
_SAFE_FIELD = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")

_LIST_BASE_COLUMNS = (
    "id",
    "type",
    "name",
    "description",
    "workflow_state",
    "content_hash",
    "created_at",
    "source_uri",
)
_TRAIT_READ_COLUMNS = ("lifecycle", "confidence_band", "adoption")


def _entities_list_select_columns(conn: sqlite3.Connection) -> str:
    """PRAGMA-safe SELECT list for entity list / read projection."""
    table_cols = {
        row[1] for row in conn.execute("PRAGMA table_info(entities)").fetchall()
    }
    parts = list(_LIST_BASE_COLUMNS)
    for col in _TRAIT_READ_COLUMNS:
        if col in table_cols:
            parts.insert(parts.index("created_at"), col)
    return ", ".join(parts)


def _build_field_projection(
    conn: sqlite3.Connection, fields: list[str]
) -> tuple[str, list[str]]:
    """Return (SELECT-list SQL, ordered output keys) for a projected query.

    `id` is always included. Base columns select directly; non-column names
    resolve as json_extract(attributes,'$.<name>') AS <name>. ``status`` is
    never SQL-selected — trait columns load and Option C synthesis projects it.
    Field names are validated against a simple identifier grammar to keep them
    out of SQL string interpolation risk (no params for identifiers/JSON paths).
    """
    table_cols = {
        row[1] for row in conn.execute("PRAGMA table_info(entities)").fetchall()
    }
    trait_cols = [c for c in _TRAIT_READ_COLUMNS if c in table_cols]
    out_keys: list[str] = ["id"]
    select_parts: list[str] = ["id"]
    trait_selected = False
    for raw in fields:
        name = raw.strip()
        if not name or name == "id" or not _SAFE_FIELD.fullmatch(name):
            continue
        if name == "status":
            out_keys.append("status")
            if trait_cols and not trait_selected:
                select_parts.extend(trait_cols)
                trait_selected = True
            for axis_col in ("type", "workflow_state"):
                if axis_col in table_cols and axis_col not in select_parts:
                    select_parts.append(axis_col)
            continue
        out_keys.append(name)
        if name in _PROJECTABLE_COLUMNS:
            select_parts.append(name)
        else:
            select_parts.append(f"json_extract(attributes, '$.{name}') AS {name}")
    return ", ".join(select_parts), out_keys


def _project_row(row: dict[str, object], out_keys: list[str]) -> dict[str, object]:
    """Keep only the projected keys; decode JSON-list attribute values.

    json_extract returns a JSON-encoded string for list/object values; decode
    those so e.g. applicable_agents comes back as a Python list, not a string.
    """
    out: dict[str, object] = {}
    for k in out_keys:
        v = row.get(k)
        if isinstance(v, str) and v[:1] in ("[", "{"):
            try:
                v = json.loads(v)
            except ValueError:
                pass
        out[k] = v
    return out


def list_entities_impl(
    conn: sqlite3.Connection,
    *,
    entity_type: str | None = None,
    category: str | None = None,
    workflow_state: str | None = None,
    limit: int = 50,
    for_agent: str | None = None,
    query: str | None = None,
    content_hash: str | None = None,
    fields: list[str] | None = None,
    include_non_active: bool = False,
) -> dict[str, object]:
    if category is not None:
        species = category_species(category)
        if species is None:
            known = sorted(CATEGORY_SPECIES.keys())
            return {"error": f"Unknown category {category!r}; known: {known}"}
        if entity_type is not None:
            if entity_type not in species:
                return {"items": []}
        else:
            placeholders = ", ".join("?" * len(species))
            entity_type_filter = f"type IN ({placeholders})"
            species_params: list[str] = sorted(species)
    else:
        entity_type_filter = None
        species_params = []

    clauses: list[str] = []
    params: list[object] = []

    if entity_type:
        clauses.append("type = ?")
        params.append(entity_type)
    elif entity_type_filter:
        clauses.append(entity_type_filter)
        params.extend(species_params)

    if workflow_state is not None:
        clauses.append("workflow_state = ?")
        params.append(workflow_state)

    if for_agent:
        canonical = canonical_seat_or_422(for_agent)
        if entity_type in ("agent_skill", "skill"):
            pass
        elif entity_type is not None:
            clauses.append(
                "EXISTS (SELECT 1 FROM json_each("
                "COALESCE(json_extract(attributes, '$.applicable_agents'), "
                "json_array('*'))) WHERE value IN ('*', ?))"
            )
            params.append(canonical)
        else:
            clauses.append(
                "("
                "type IN ('agent_skill', 'skill') "
                "OR EXISTS ("
                "SELECT 1 FROM json_each("
                "COALESCE(json_extract(attributes, '$.applicable_agents'), "
                "json_array('*'))) WHERE value IN ('*', ?))"
                ")"
            )
            params.append(canonical)

    if content_hash is not None:
        # Strip sha256: prefix — the column stores raw hex. Callers may
        # pass either form; normalise here so both work.
        normalized_hash = content_hash.removeprefix("sha256:")
        if normalized_hash:
            clauses.append("content_hash = ?")
            params.append(normalized_hash)

    # Case-insensitive LITERAL substring filter on id and name. SQLite
    # LIKE is ASCII case-insensitive by default (no PRAGMA
    # case_sensitive_like changes assumed). `%` and `_` in user input are
    # escaped so they match literally rather than acting as LIKE
    # wildcards — without escaping, `query="%"` returns all rows and
    # `query="abc_def"` would match `abcXdef`. Empty/whitespace-only
    # query is treated as absent.
    if query is not None:
        stripped = query.strip()
        if stripped:
            escaped = (
                stripped.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
            )
            pattern = f"%{escaped}%"
            lower_pattern = pattern.lower()
            clauses.append(
                "(id LIKE ? ESCAPE '\\' OR name LIKE ? ESCAPE '\\' "
                "OR lower(coalesce(description, '')) LIKE ? ESCAPE '\\')"
            )
            params.append(pattern)
            params.append(pattern)
            params.append(lower_pattern)

    if not include_non_active:
        clauses.append("(type NOT IN ('agent_skill', 'skill') OR lifecycle = ?)")
        params.append(DISCOVERABLE_SKILL_LIFECYCLE)

    where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
    if fields:
        select_sql, out_keys = _build_field_projection(conn, fields)
        sql = (
            f"SELECT {select_sql} FROM entities{where} ORDER BY created_at DESC LIMIT ?"
        )
        params.append(limit)
        rows = db_query(conn, sql, tuple(params))
        items: list[dict[str, object]] = []
        for row in rows:
            item = _project_row(row, out_keys)
            if "status" in item:
                cf = confidence_field(conn, str(row.get("type", "")))
                item["status"] = project_status_field_value(row, confidence_field=cf)
            items.append(item)
        return {"items": items}

    list_cols = _entities_list_select_columns(conn)
    sql = f"SELECT {list_cols} FROM entities{where} ORDER BY created_at DESC LIMIT ?"
    params.append(limit)
    rows = db_query(conn, sql, tuple(params))
    projected = [
        apply_option_c_read_projection(
            row, confidence_field=confidence_field(conn, str(row.get("type", "")))
        )
        for row in rows
    ]
    return {"items": [EntitySummary(**row).model_dump() for row in projected]}


def update_entity_impl(
    conn: sqlite3.Connection,
    *,
    entity_id: str,
    updates: dict[str, object],
    commit: bool = True,
    post_commit_emits: list[Callable[[], None]] | None = None,
    intent: str = "full",
) -> dict[str, object]:
    """Update an entity in place.

    Event emission for workflow_state transitions is deferred until after
    commit so that a rolled-back transaction does not leave a false signal
    on the bus. When ``commit=True`` (default), the emit fires inline after
    ``conn.commit()``. When ``commit=False``, the caller MUST pass
    ``post_commit_emits`` (a list to receive deferred callbacks); the caller
    is then responsible for invoking each callback AFTER its own commit.
    If ``commit=False`` and ``post_commit_emits`` is None, the workflow
    closure-gap signal is dropped silently rather than fired pre-commit.
    """
    full_rows = db_query(conn, "SELECT * FROM entities WHERE id = ?", (entity_id,))
    if not full_rows:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Entity not found: {entity_id}",
        )
    prior = decode_row(full_rows[0], ENTITY_JSON_FIELDS)
    prior_workflow_state = prior.get("workflow_state")

    # Write-side enum guard: a caller-supplied status outside the valid enum
    # corrupts the row (EntityDetail read-back 500s). Reject before any write.
    incoming_status = updates.get("status")
    if incoming_status is not None and incoming_status not in _VALID_ENTITY_STATUS:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail={
                "error": "invalid_status",
                "message": f"status {incoming_status!r} is not a valid EntityStatus",
                "valid_status": sorted(_VALID_ENTITY_STATUS),
            },
        )

    supplied_attributes: dict[str, object] | None = None
    if "attributes" in updates and updates["attributes"] is not None:
        try:
            validated_attrs = EntityUpdate.model_validate(
                {"attributes": updates["attributes"]}
            )
        except ValidationError as exc:
            raise entity_payload_validation_exception(exc) from exc
        updates = {**updates, "attributes": validated_attrs.attributes}
        if validated_attrs.attributes is not None:
            supplied_attributes = dict(validated_attrs.attributes)

    reject_workflow_state_attribute_copy(
        supplied_attributes, prior.get("attributes")
    )

    # Trait cutover: map legacy ``status`` payloads to trait columns; never
    # UPDATE entities.status when Phase 0 columns exist.
    prior_status_corrupt = prior_confidence_corrupt(prior, _VALID_ENTITY_STATUS)
    trait_cols = entity_has_trait_columns(conn)
    if incoming_status is not None and trait_cols:
        if incoming_status in _CONFIDENCE_AXIS_STATUS and not prior_status_corrupt:
            logger.info(
                "Ignoring hand-set confidence-axis status=%r on entity_update "
                "id=%s (confidence is derived from assertions)",
                incoming_status,
                entity_id,
            )
            updates = {k: v for k, v in updates.items() if k != "status"}
        else:
            if prior_status_corrupt:
                logger.warning(
                    "Repairing corrupt entity traits via status: id=%s prior=%r -> %r",
                    entity_id,
                    prior.get("status"),
                    incoming_status,
                )
            updates = redirect_status_update_to_traits(conn, updates)
        updates = {k: v for k, v in updates.items() if k != "status"}

    prior_name = prior.get("name")
    name_changed = "name" in updates and updates["name"] != prior_name
    prior_name_retained = False
    if name_changed:
        prior_aliases = prior.get("aliases")
        alias_list = list(prior_aliases) if isinstance(prior_aliases, list) else []
        if prior_name and str(prior_name) not in alias_list:
            prior_name_retained = True
            alias_list = [*alias_list, str(prior_name)]
        if "aliases" in updates and isinstance(updates["aliases"], list):
            for alias in updates["aliases"]:
                text = str(alias)
                if text not in alias_list:
                    alias_list.append(text)
            updates = {**updates, "aliases": alias_list}
        elif prior_name_retained:
            updates = {**updates, "aliases": alias_list}

    if "name" in updates or "aliases" in updates:
        resolved_name = str(updates.get("name", prior.get("name")) or "")
        caller_aliases = updates.get("aliases") if "aliases" in updates else prior.get("aliases")
        alias_input = (
            list(caller_aliases) if isinstance(caller_aliases, list) else None
        )
        updates = {
            **updates,
            "aliases": mint_entity_create_aliases(
                entity_id,
                resolved_name,
                alias_input,
            ),
        }
        if name_changed and prior_name:
            prior_name_retained = str(prior_name) in updates["aliases"]

    merged: dict[str, object] = dict(prior)
    for field, value in updates.items():
        if value is None:
            continue
        if field == "attributes" and isinstance(value, dict):
            base_attrs = dict(merged.get("attributes") or {})
            base_attrs.update(value)
            merged["attributes"] = base_attrs
        else:
            merged[field] = value

    # The SQL write below iterates ``updates`` — reflect the merged attributes
    # back so a partial attributes update merges into the prior blob rather than
    # overwriting it (the merge above is otherwise dead for persistence).
    if "attributes" in updates and isinstance(updates["attributes"], dict):
        updates = {**updates, "attributes": merged["attributes"]}

    updates = normalize_update_write(prior=prior, updates=updates)
    for normalized_field in ("attributes", "source_uri", "content_hash"):
        if normalized_field in updates:
            merged[normalized_field] = updates[normalized_field]

    if str(prior.get("type")) == "role":
        _enforce_role_entity_lint(
            entity_id=str(merged["id"]),
            entity_type=str(merged["type"]),
            name=str(merged.get("name") or ""),
            description=(
                str(merged["description"])
                if merged.get("description") is not None
                else None
            ),
            attributes=merged.get("attributes"),
        )

    if "workflow_state" in updates and updates["workflow_state"] is not None:
        validate_workflow_state(
            conn, str(prior["type"]), str(updates["workflow_state"])
        )
        # Condition entities have no terminal/closure state. Reject any attempt
        # to move them to done/resolved/closed.
        if str(prior.get("type")) == "condition":
            _reject_condition_closure_attempt(str(updates["workflow_state"]))
        enforce_live_verify_on_done(
            conn,
            entity_id=entity_id,
            entity_type=str(prior["type"]),
            new_workflow_state=str(updates["workflow_state"]),
            prior_workflow_state=(
                str(prior_workflow_state) if prior_workflow_state is not None else None
            ),
            attributes=merged.get("attributes"),
        )

    if "attributes" in updates:
        attrs = merged.get("attributes")
        validate_required_attributes(
            conn,
            str(prior["type"]),
            attrs if isinstance(attrs, dict) else None,
        )
        validate_distilled_attributes(
            conn,
            str(prior["type"]),
            supplied_attributes,
        )

    if str(prior.get("type")) in ("agent_skill", "rule", "skill"):
        attrs = merged.get("attributes")
        if isinstance(attrs, dict):
            validate_applicable_agents(attrs)
            validate_capabilities_required(attrs)
            validate_scope(attrs)

    sets: list[str] = []
    params: list[object] = []
    for field, value in updates.items():
        if field in JSON_COLUMNS:
            value = json_encode(value)
        sets.append(f"{field} = ?")
        params.append(value)

    if not sets:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="No updatable fields provided",
        )

    now = datetime.datetime.now(tz=datetime.UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    sets.append("updated_at = ?")
    params.append(now)
    params.append(entity_id)
    conn.execute(f"UPDATE entities SET {', '.join(sets)} WHERE id = ?", tuple(params))

    # Re-sync alias rows when name, aliases, or lifecycle change. A lifecycle-only
    # transition to a non-live value must evict alias rows even without an
    # explicit aliases key; sync_entity_aliases owns the live/non-live decision.
    if "name" in updates or "aliases" in updates or "lifecycle" in updates:
        aliases_value = (
            updates["aliases"] if "aliases" in updates else prior.get("aliases")
        )
        sync_name = updates["name"] if "name" in updates else prior.get("name")
        sync_entity_aliases(
            conn,
            entity_id=entity_id,
            entity_type=str(prior["type"]),
            name=str(sync_name) if sync_name is not None else None,
            aliases=aliases_value if isinstance(aliases_value, list) else None,
            lifecycle=updates.get("lifecycle", prior.get("lifecycle")),
        )

    new_workflow_state = updates.get("workflow_state")
    closure_gap_emit: Callable[[], None] | None = None
    if isinstance(new_workflow_state, str):
        # Snapshot the predicate inputs while the transaction is still open.
        # The emit fires AFTER commit so a rolled-back transaction does not
        # leave a false cortex.todo.closure.gap signal on the bus.
        _entity_type_snap = str(prior["type"])
        _new_ws_snap = new_workflow_state
        _prior_ws_snap = (
            str(prior_workflow_state) if prior_workflow_state is not None else None
        )

        def _deferred_emit(
            _conn: sqlite3.Connection = conn,
            _eid: str = entity_id,
            _et: str = _entity_type_snap,
            _new: str = _new_ws_snap,
            _prior: str | None = _prior_ws_snap,
        ) -> None:
            emit_todo_done_side_effects(
                _conn,
                entity_id=_eid,
                entity_type=_et,
                new_workflow_state=_new,
                prior_workflow_state=_prior,
            )

        closure_gap_emit = _deferred_emit

    source_uri_emit: Callable[[], None] | None = None
    if "source_uri" in updates:
        _eid_su = entity_id
        _new_su = updates.get("source_uri")

        def _deferred_source_emit(
            _eid: str = _eid_su,
            _new: object = _new_su,
        ) -> None:
            cortex_entity_source_changed(
                entity_id=_eid,
                change="dropped" if not _new else "changed",
                source_uri=_new if isinstance(_new, str) else None,
            )

        source_uri_emit = _deferred_source_emit

    name_change_emit: Callable[[], None] | None = None
    if name_changed:
        _eid_nm = entity_id
        _prior_nm = str(prior_name) if prior_name is not None else ""
        _new_nm = str(updates.get("name", prior_name or ""))

        def _deferred_name_emit(
            _eid: str = _eid_nm,
            _prior: str = _prior_nm,
            _name: str = _new_nm,
            _retained: bool = prior_name_retained,
        ) -> None:
            cortex_entity_name_changed(
                entity_id=_eid,
                prior_name=_prior,
                name=_name,
                prior_name_retained=_retained,
            )

        name_change_emit = _deferred_name_emit

    from .entity_fts import reindex_entity_fts_conn

    reindex_entity_fts_conn(conn, entity_id)

    if commit:
        conn.commit()
        if closure_gap_emit is not None:
            closure_gap_emit()
        if source_uri_emit is not None:
            source_uri_emit()
        if name_change_emit is not None:
            name_change_emit()
    else:
        if closure_gap_emit is not None and post_commit_emits is not None:
            post_commit_emits.append(closure_gap_emit)
        if source_uri_emit is not None and post_commit_emits is not None:
            post_commit_emits.append(source_uri_emit)
        if name_change_emit is not None and post_commit_emits is not None:
            post_commit_emits.append(name_change_emit)

    if not commit:
        # Bulk callers (commit=False) discard the return value; avoid
        # get_entity_impl — it commits for entity_access_log and would
        # break the outer transaction.
        rows = db_query(conn, "SELECT * FROM entities WHERE id = ?", (entity_id,))
        decoded = decode_row(rows[0], ENTITY_JSON_FIELDS)
        detail_row = apply_option_c_read_projection(
            decoded,
            confidence_field=confidence_field(conn, str(decoded.get("type", ""))),
        )
        return EntityDetail(**detail_row, assertions=[]).model_dump(mode="json")

    if intent == "card":
        return get_entity_card(conn, entity_id=entity_id, source="boot")
    return get_entity_impl(conn, entity_id=entity_id, source="boot")


_CONDITION_FORBIDDEN_STATES = frozenset(
    {"done", "resolved", "closed", "cancelled", "completed"}
)


def _reject_condition_closure_attempt(new_state: str) -> None:
    if new_state in _CONDITION_FORBIDDEN_STATES:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail={
                "error": "condition_closure_forbidden",
                "message": (
                    f"Condition entities cannot be moved to terminal state {new_state!r}. "
                    "To acknowledge integration use lifecycle=integrated; "
                    "to retire, use lifecycle=historical."
                ),
                "forbidden_states": sorted(_CONDITION_FORBIDDEN_STATES),
            },
        )


def _gate_condition_admission(conn: sqlite3.Connection, body: EntityCreate) -> None:
    """Invoke the condition admission rubric; raise 422 on reject/route_to_todo.

    On admit_with_children the condition entity is created first (by the caller)
    and the ``child_intent`` is stored in attributes for downstream trigger
    processing. entity_merge instructs the caller to use the existing entity.
    """
    from .condition_admission import AdmissionInput, classify

    attrs = body.attributes or {}
    intent_category = str(attrs.get("intent_category", "enduring_fact"))
    try:
        inp = AdmissionInput(
            slug=body.id,
            intent_category=intent_category,
            temporality=str(attrs.get("temporality", "ongoing")),
            is_false_admission=bool(attrs.get("is_false_admission", False)),
            is_duplicate_of=str(attrs["is_duplicate_of"])
            if attrs.get("is_duplicate_of")
            else None,
            is_obsolete_ref=bool(attrs.get("is_obsolete_ref", False)),
            has_recurrent_maintenance=bool(
                attrs.get("has_recurrent_maintenance", False)
            ),
        )
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail={"error": "condition_admission_input_invalid", "message": str(exc)},
        ) from exc

    result = classify(inp)
    if result.disposition in ("reject",):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail={
                "error": "condition_admission_rejected",
                "category": result.category,
                "reason": result.reason,
                "disposition": result.disposition,
            },
        )
    if result.disposition == "entity_merge":
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail={
                "error": "condition_admission_entity_merge",
                "category": result.category,
                "reason": result.reason,
                "disposition": result.disposition,
                "merge_target": inp.is_duplicate_of,
            },
        )
    if result.disposition == "route_to_todo":
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail={
                "error": "condition_admission_route_to_todo",
                "category": result.category,
                "reason": result.reason,
                "disposition": result.disposition,
            },
        )
    # admit or admit_with_children: store child_intent hint for downstream spawn
    if result.disposition == "admit_with_children" and result.child_intent:
        existing_attrs = dict(body.attributes or {})
        existing_attrs["_admission_child_intent"] = result.child_intent
        body = body.model_copy(update={"attributes": existing_attrs})


def create_entity_impl(
    conn: sqlite3.Connection, payload: dict[str, object], commit: bool = True
) -> dict[str, object]:
    source_uri_set = "source_uri" in payload
    content_hash_set = "content_hash" in payload
    try:
        body = EntityCreate.model_validate(payload)
    except ValidationError as exc:
        raise entity_payload_validation_exception(exc) from exc

    reject_workflow_state_attribute_copy(body.attributes, None)

    minted_create = is_minted_type(body.type)
    if minted_create:
        if body.id is not None and str(body.id).strip():
            reject_minted_type_id_supplied(body.type, str(body.id).strip())
        check_duplicate_name(
            conn,
            entity_type=body.type,
            name=body.name,
            duplicate_name_ok=bool(body.duplicate_name_ok),
        )
        body = body.model_copy(update={"id": mint_entity_id(body.type)})
    else:
        if body.id is None or not str(body.id).strip():
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail={
                    "error": "missing_required_fields",
                    "field": "id",
                    "message": "id is required",
                },
            )
        body = body.model_copy(
            update={"id": canonicalize_entity_id(str(body.id), body.type)}
        )

    body = normalize_create_write(
        body,
        source_uri_supplied=source_uri_set,
        content_hash_supplied=content_hash_set,
    )

    merged_aliases = mint_entity_create_aliases(
        str(body.id),
        body.name,
        list(body.aliases) if body.aliases else None,
    )
    if merged_aliases != (body.aliases or []):
        body = body.model_copy(update={"aliases": merged_aliases})

    now = datetime.datetime.now(tz=datetime.UTC).strftime("%Y-%m-%dT%H:%M:%SZ")

    if body.type == "role":
        _enforce_role_entity_lint(
            entity_id=body.id,
            entity_type=body.type,
            name=body.name,
            description=body.description,
            attributes=dict(body.attributes or {}),
        )

    validate_required_attributes(conn, body.type, body.attributes)
    validate_distilled_attributes(conn, body.type, body.attributes)
    validate_surface_visibility(conn, body.type, body.attributes)

    if body.type == "todo":
        from implement_admission.density_triage_create_gate import (
            validate_todo_density_triage_at_create,
        )

        validate_todo_density_triage_at_create(body.id, body.attributes)

    if body.type == "condition":
        _gate_condition_admission(conn, body)

    if body.type in ("agent_skill", "rule", "skill"):
        validate_applicable_agents(
            dict(body.attributes) if body.attributes is not None else None
        )
        validate_capabilities_required(
            dict(body.attributes) if body.attributes is not None else None
        )
        validate_scope(dict(body.attributes) if body.attributes is not None else None)

    # Spec § 1.3 — exhibit entities require a `belongs_to (case:<slug>)`
    # relationship at write time. The hook validates the ID grammar and
    # the parent case's existence BEFORE the entity INSERT so a missing
    # case rejects the whole transaction.
    exhibit_parent_case_id = enforce_exhibit_belongs_to(
        conn,
        entity_id=body.id,
        entity_type=body.type,
    )

    workflow_state = body.workflow_state
    if workflow_state is not None:
        validate_workflow_state(conn, body.type, workflow_state)
    else:
        schema = workflow_schema(conn, body.type)
        if schema is not None:
            workflow_state = str(schema["initial_state"])

    if body.status is not None and body.status not in _VALID_ENTITY_STATUS:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail={
                "error": "invalid_status",
                "message": f"status {body.status!r} is not a valid EntityStatus",
                "valid_status": sorted(_VALID_ENTITY_STATUS),
            },
        )
    if body.status is not None and body.status in _CONFIDENCE_AXIS_STATUS:
        logger.info(
            "Ignoring hand-set confidence-axis status=%r on entity_create id=%s "
            "(confidence is derived from assertions)",
            body.status,
            body.id,
        )
    birth = resolve_birth_traits(
        body.type,
        body.status,
        provisional_birth_types=_PROVISIONAL_BIRTH_TYPES,
    )
    trait_cols, trait_vals = trait_insert_extras(conn, birth)

    insert_cols = [
        "id",
        "type",
        "name",
        "description",
        "workflow_state",
        "aliases",
        "attributes",
        "notes",
        "source_uri",
        "content_hash",
        "retention_policy",
        "retention_ttl_days",
        "created_at",
        "updated_at",
    ]
    insert_vals: list[object] = [
        body.id,
        body.type,
        body.name,
        body.description,
        workflow_state,
        json_encode(body.aliases),
        json_encode(body.attributes),
        body.notes,
        body.source_uri,
        body.content_hash,
        body.retention_policy or "permanent",
        body.retention_ttl_days,
        now,
        now,
    ]
    insert_cols.extend(trait_cols)
    insert_vals.extend(trait_vals)
    placeholders = ", ".join(["?"] * len(insert_vals))
    conn.execute(
        f"INSERT INTO entities ({', '.join(insert_cols)}) VALUES ({placeholders})",
        tuple(insert_vals),
    )
    sync_entity_aliases(
        conn,
        entity_id=body.id,
        entity_type=body.type,
        name=body.name,
        aliases=body.aliases,
    )
    # Spec § 1.3 — auto-create the exhibit→case `belongs_to` row inside
    # the same transaction. enforce_exhibit_belongs_to above already
    # confirmed the parent case exists; this insert is the side-effect.
    if exhibit_parent_case_id is not None:
        insert_exhibit_belongs_to_relationship(
            conn,
            exhibit_id=body.id,
            case_id=exhibit_parent_case_id,
        )
    from .entity_fts import reindex_entity_fts_conn

    reindex_entity_fts_conn(conn, str(body.id))
    if commit:
        conn.commit()
        if minted_create:
            cortex_entity_id_minted(
                entity_id=body.id,
                entity_type=body.type,
                mint="ulid",
            )
        if body.source_uri:
            # Refresh nudge for the RAG EntityAdmissionGate; backstop self-heals
            # if this races a deferred commit (commit=False callers are covered
            # by the periodic backstop). Never blocks the write path.
            cortex_entity_source_changed(
                entity_id=body.id, change="set", source_uri=body.source_uri
            )
    rows = db_query(conn, "SELECT * FROM entities WHERE id = ?", (body.id,))
    if not rows:
        logger.error("Entity create succeeded but no row returned for id=%s", body.id)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Entity created but could not be read back",
        )
    decoded = decode_row(rows[0], ENTITY_JSON_FIELDS)
    detail_row = apply_option_c_read_projection(
        decoded,
        confidence_field=confidence_field(conn, str(decoded.get("type", ""))),
    )
    return EntityDetail(**detail_row, assertions=[]).model_dump(mode="json")


# Module-level convenience for callers that want a connection-scoped variant.
def list_entities_with_conn(**kwargs: object) -> dict[str, list[dict[str, object]]]:
    with cortex_conn() as conn:
        return list_entities_impl(conn, **kwargs)  # type: ignore[arg-type]
