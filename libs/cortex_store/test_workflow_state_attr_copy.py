"""Refuse new/changed attributes.workflow_state copies (todo:cortex-workflow-state-one-home)."""

from __future__ import annotations

import json
import sqlite3
from typing import Any

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from cortex_store._intent_card_test_fixtures import insert_entity
from cortex_store.conftest import bind_cortex_db
from cortex_store.dispatch_ops import execute_op
from cortex_store.entity_crud import create_entity_impl, update_entity_impl
from cortex_store.entity_state_fold import fold_claim
from cortex_store.workflow_state import (
    WORKFLOW_STATE_IN_ATTRIBUTES_DETAIL,
    reject_workflow_state_attribute_copy,
)


def _row_tuple(conn: sqlite3.Connection, entity_id: str) -> tuple[Any, ...]:
    row = conn.execute("SELECT * FROM entities WHERE id = ?", (entity_id,)).fetchone()
    assert row is not None
    return tuple(row)


def _insert_status_assertion(
    conn: sqlite3.Connection,
    *,
    entity_id: str,
    claim: str,
    predicate_form: str,
    evidence_uris: str,
) -> int:
    ts = "2026-01-01T00:00:00Z"
    cur = conn.execute(
        "INSERT INTO assertions (entity_id, claim, confidence, predicate_form, "
        "derivation_type, evidence_uris, entrenchment_score, created_at, updated_at, observed_at) "
        "VALUES (?, ?, 'confirmed', ?, 'direct_observation', ?, 0.5, ?, ?, ?)",
        (entity_id, claim, predicate_form, evidence_uris, ts, ts, ts),
    )
    conn.commit()
    return int(cur.lastrowid)


@pytest.mark.parametrize("value", ["open", "done", None])
def test_create_refuses_new_workflow_state_copy(
    migrated_conn: sqlite3.Connection, value: object
) -> None:
    eid = f"model:ws-create-{value!s}"
    with pytest.raises(HTTPException) as exc:
        create_entity_impl(
            migrated_conn,
            {
                "id": eid,
                "type": "model",
                "name": "create copy",
                "attributes": {"workflow_state": value},
            },
        )
    assert exc.value.status_code == 422
    assert exc.value.detail == WORKFLOW_STATE_IN_ATTRIBUTES_DETAIL
    assert (
        migrated_conn.execute("SELECT 1 FROM entities WHERE id = ?", (eid,)).fetchone()
        is None
    )


def test_update_refuses_new_copy_when_stored_has_no_key(
    migrated_conn: sqlite3.Connection,
) -> None:
    eid = "model:ws-new-on-update"
    create_entity_impl(
        migrated_conn,
        {"id": eid, "type": "model", "name": "plain", "attributes": {"note": "a"}},
    )
    before = _row_tuple(migrated_conn, eid)
    with pytest.raises(HTTPException) as exc:
        update_entity_impl(
            migrated_conn,
            entity_id=eid,
            updates={"attributes": {"workflow_state": "done"}},
        )
    assert exc.value.status_code == 422
    assert exc.value.detail == WORKFLOW_STATE_IN_ATTRIBUTES_DETAIL
    assert _row_tuple(migrated_conn, eid) == before


@pytest.mark.parametrize(
    ("stored", "supplied"),
    [
        ("open", "done"),
        ("open", None),
        (None, "open"),
    ],
)
def test_update_refuses_changed_copy(
    migrated_conn: sqlite3.Connection, stored: object, supplied: object
) -> None:
    eid = f"model:ws-chg-{stored!s}-{supplied!s}"
    insert_entity(
        migrated_conn,
        entity_id=eid,
        entity_type="model",
        name="chg",
        attributes=json.dumps({"workflow_state": stored, "keep": 1}),
    )
    before = _row_tuple(migrated_conn, eid)
    with pytest.raises(HTTPException) as exc:
        update_entity_impl(
            migrated_conn,
            entity_id=eid,
            updates={"attributes": {"workflow_state": supplied}},
        )
    assert exc.value.detail == WORKFLOW_STATE_IN_ATTRIBUTES_DETAIL
    assert _row_tuple(migrated_conn, eid) == before


def test_identical_repeat_updates_other_keys(
    migrated_conn: sqlite3.Connection,
) -> None:
    eid = "model:ws-echo-open"
    insert_entity(
        migrated_conn,
        entity_id=eid,
        entity_type="model",
        name="echo",
        attributes=json.dumps({"workflow_state": "open"}),
    )
    update_entity_impl(
        migrated_conn,
        entity_id=eid,
        updates={"attributes": {"workflow_state": "open", "note": "x"}},
    )
    raw = migrated_conn.execute(
        "SELECT attributes FROM entities WHERE id = ?", (eid,)
    ).fetchone()["attributes"]
    attrs = json.loads(raw)
    assert attrs["note"] == "x"
    assert attrs["workflow_state"] == "open"


def test_stored_null_echo_passes(migrated_conn: sqlite3.Connection) -> None:
    eid = "model:ws-null-echo"
    insert_entity(
        migrated_conn,
        entity_id=eid,
        entity_type="model",
        name="null echo",
        attributes=json.dumps({"workflow_state": None}),
    )
    update_entity_impl(
        migrated_conn,
        entity_id=eid,
        updates={"attributes": {"workflow_state": None}},
    )


def test_top_level_workflow_state_with_echoed_copy(
    migrated_conn: sqlite3.Connection,
) -> None:
    eid = "todo:ws-top-echo"
    insert_entity(
        migrated_conn,
        entity_id=eid,
        entity_type="todo",
        name="todo echo",
        workflow_state="open",
        attributes=json.dumps({"workflow_state": "open"}),
    )
    update_entity_impl(
        migrated_conn,
        entity_id=eid,
        updates={
            "workflow_state": "in_progress",
            "attributes": {"workflow_state": "open"},
        },
    )
    row = migrated_conn.execute(
        "SELECT workflow_state, attributes FROM entities WHERE id = ?", (eid,)
    ).fetchone()
    assert row["workflow_state"] == "in_progress"
    attrs = json.loads(row["attributes"])
    assert attrs["workflow_state"] == "open"


def test_fold_workflow_state_with_stored_copy_open(
    migrated_conn: sqlite3.Connection,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    events: list[tuple[str, dict[str, Any]]] = []

    def _capture(signal: str, **payload: Any) -> None:
        events.append((signal, payload))

    monkeypatch.setattr("cortex_store.event_publisher.record", _capture)
    eid = "todo:ws-fold-copy"
    insert_entity(
        migrated_conn,
        entity_id=eid,
        entity_type="todo",
        name="fold copy",
        workflow_state="open",
        attributes=json.dumps({"workflow_state": "open"}),
    )
    aid = _insert_status_assertion(
        migrated_conn,
        entity_id=eid,
        claim="in_progress",
        predicate_form=f"status({eid}, in_progress, current)",
        evidence_uris='["cortex://notes/evidence.md"]',
    )
    r = fold_claim(migrated_conn, eid, aid, "workflow_state")
    assert r.outcome == "folded"
    row = migrated_conn.execute(
        "SELECT workflow_state, attributes FROM entities WHERE id = ?", (eid,)
    ).fetchone()
    assert row["workflow_state"] == "in_progress"
    assert json.loads(row["attributes"])["workflow_state"] == "open"


@pytest.mark.offline
def test_bulk_upsert_refuses_changed_copy_rolls_back(
    migrated_db_template: Any,
    tmp_path: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pathlib import Path

    from cortex_store import db as cortex_db
    from cortex_store._test_db_bootstrap import copy_template_db

    db_path = Path(tmp_path) / "bulk_ws.db"
    copy_template_db(migrated_db_template, db_path)
    bind_cortex_db(monkeypatch, db_path)
    eid = "model:ws-bulk-open"
    plain_id = "model:ws-bulk-plain"
    with cortex_db.cortex_conn() as conn:
        insert_entity(
            conn,
            entity_id=eid,
            entity_type="model",
            name="bulk",
            attributes=json.dumps({"workflow_state": "open"}),
        )
        insert_entity(
            conn,
            entity_id=plain_id,
            entity_type="model",
            name="plain",
            attributes=json.dumps({"tag": "t0"}),
        )
        before = {
            eid: _row_tuple(conn, eid),
            plain_id: _row_tuple(conn, plain_id),
        }
    payload = {
        "entities": [
            {
                "id": plain_id,
                "type": "model",
                "name": "Plain touched",
                "attributes": {"tag": "t1"},
                "if_exists": "update",
            },
            {
                "id": eid,
                "type": "model",
                "name": "bad copy",
                "attributes": {"workflow_state": "done"},
                "if_exists": "update",
            },
        ],
        "if_exists": "update",
    }
    result = execute_op("entities_bulk_upsert", payload)
    assert result.get("status_code") == 422
    assert result.get("operation") == "entities_bulk_upsert"
    assert result.get("rolled_back") is True
    assert result.get("failed_index") == 1
    assert result.get("error") == WORKFLOW_STATE_IN_ATTRIBUTES_DETAIL
    with cortex_db.cortex_conn() as conn:
        assert _row_tuple(conn, eid) == before[eid]
        assert _row_tuple(conn, plain_id) == before[plain_id]


def test_bulk_upsert_refuses_create_with_key(
    migrated_db_path: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bind_cortex_db(monkeypatch, migrated_db_path)
    eid = "model:ws-bulk-create-bad"
    result = execute_op(
        "entities_bulk_upsert",
        {
            "entities": [
                {
                    "id": eid,
                    "type": "model",
                    "name": "bad create",
                    "attributes": {"workflow_state": "open"},
                }
            ],
            "if_exists": "fail",
        },
    )
    assert result.get("status_code") == 422
    assert result.get("error") == WORKFLOW_STATE_IN_ATTRIBUTES_DETAIL


def test_nonserializable_copy_refuses_with_d1_detail() -> None:
    class Boom:
        pass

    with pytest.raises(HTTPException) as exc:
        reject_workflow_state_attribute_copy(
            {"workflow_state": Boom()}, {"workflow_state": "open"}
        )
    assert exc.value.status_code == 422
    assert exc.value.detail == WORKFLOW_STATE_IN_ATTRIBUTES_DETAIL


def test_canon_true_vs_one_refused() -> None:
    with pytest.raises(HTTPException) as exc:
        reject_workflow_state_attribute_copy(
            {"workflow_state": 1}, {"workflow_state": True}
        )
    assert exc.value.status_code == 422
    assert exc.value.detail == WORKFLOW_STATE_IN_ATTRIBUTES_DETAIL


def test_canon_one_vs_one_point_zero_refused() -> None:
    with pytest.raises(HTTPException) as exc:
        reject_workflow_state_attribute_copy(
            {"workflow_state": 1.0}, {"workflow_state": 1}
        )
    assert exc.value.status_code == 422
    assert exc.value.detail == WORKFLOW_STATE_IN_ATTRIBUTES_DETAIL


def test_canon_nested_object_key_order_echo_passes() -> None:
    stored = {"workflow_state": {"b": 2, "a": 1}, "note": "x"}
    reject_workflow_state_attribute_copy(
        {"workflow_state": {"a": 1, "b": 2}, "note": "y"},
        stored,
    )


def test_canon_unicode_text_echo_passes() -> None:
    reject_workflow_state_attribute_copy(
        {"workflow_state": "café"},
        {"workflow_state": "café", "other": 1},
    )


def test_http_post_and_patch_return_d1_detail(cortex_client: TestClient) -> None:
    create_resp = cortex_client.post(
        "/entities",
        json={
            "id": "model:http-ws-create",
            "type": "model",
            "name": "http",
            "attributes": {"workflow_state": "open"},
        },
    )
    assert create_resp.status_code == 422
    assert create_resp.json()["detail"] == WORKFLOW_STATE_IN_ATTRIBUTES_DETAIL

    create_ok = cortex_client.post(
        "/entities",
        json={"id": "model:http-ws-patch", "type": "model", "name": "patch target"},
    )
    assert create_ok.status_code in (200, 201)
    patch_resp = cortex_client.patch(
        "/entities/model:http-ws-patch",
        json={"attributes": {"workflow_state": "done"}},
    )
    assert patch_resp.status_code == 422
    assert patch_resp.json()["detail"] == WORKFLOW_STATE_IN_ATTRIBUTES_DETAIL
