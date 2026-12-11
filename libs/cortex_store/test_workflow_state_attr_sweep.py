"""Sweep redundant attributes.workflow_state copies (todo:cortex-workflow-state-one-home)."""

from __future__ import annotations

import json
import sqlite3
from typing import Any

from cortex_store._intent_card_test_fixtures import insert_entity
from cortex_store.workflow_state_attr_sweep import classify, restore, run_sweep


def _fts_snapshot(conn: sqlite3.Connection) -> list[tuple[Any, ...]]:
    rows = conn.execute(
        "SELECT entity_id, name, aliases, slug, src_fname, description "
        "FROM entities_fts ORDER BY entity_id"
    ).fetchall()
    return [tuple(r) for r in rows]


def _seed_fixture_rows(conn: sqlite3.Connection) -> dict[str, str]:
    """Return map of entity id -> pre-sweep attributes JSON."""
    specs = [
        ("todo:ws-sweep-done-agree", "todo", "done", {"workflow_state": "done"}),
        ("todo:ws-sweep-null-copy", "todo", "open", {"workflow_state": None, "k": 1}),
        (
            "decision:ws-sweep-agree",
            "decision",
            "accepted",
            {"workflow_state": "accepted"},
        ),
        ("todo:ws-sweep-mismatch", "todo", "open", {"workflow_state": "done"}),
        ("todo:ws-sweep-number", "todo", "open", {"workflow_state": 1}),
        ("todo:ws-sweep-null-col", "todo", None, {"workflow_state": "open"}),
        ("todo:ws-sweep-clean", "todo", "open", {"only": True}),
    ]
    before: dict[str, str] = {}
    for eid, etype, wf, attrs in specs:
        insert_entity(
            conn,
            entity_id=eid,
            entity_type=etype,
            name=eid,
            workflow_state=wf,
            attributes=json.dumps(attrs),
        )
        before[eid] = json.dumps(attrs, sort_keys=True)
    return before


def test_sweep_fixture_dry_run_and_apply_restore(
    migrated_conn: sqlite3.Connection,
) -> None:
    before_attrs = _seed_fixture_rows(migrated_conn)
    db_before = migrated_conn.execute(
        "SELECT id, attributes, workflow_state, updated_at FROM entities ORDER BY id"
    ).fetchall()
    fts_before = _fts_snapshot(migrated_conn)
    removed, listed = classify(migrated_conn)
    removable_ids = {r["id"] for r in removed}
    assert removable_ids == {
        "todo:ws-sweep-done-agree",
        "todo:ws-sweep-null-copy",
        "decision:ws-sweep-agree",
    }
    listed_ids = {r["id"] for r in listed}
    assert listed_ids == {
        "todo:ws-sweep-mismatch",
        "todo:ws-sweep-number",
        "todo:ws-sweep-null-col",
    }

    dry_report = run_sweep(migrated_conn, dry_run=True, now="2026-12-11T08:00:00Z")
    assert dry_report["counts"]["removed"] == 3
    assert dry_report["counts"]["listed"] == 3
    db_after_dry = migrated_conn.execute(
        "SELECT id, attributes, workflow_state, updated_at FROM entities ORDER BY id"
    ).fetchall()
    assert [tuple(r) for r in db_after_dry] == [tuple(r) for r in db_before]

    apply_report = run_sweep(migrated_conn, dry_run=False, now="2026-12-11T08:00:00Z")
    assert apply_report["counts"]["removed"] == 3
    for rid in removable_ids:
        raw = migrated_conn.execute(
            "SELECT attributes FROM entities WHERE id = ?", (rid,)
        ).fetchone()["attributes"]
        attrs = json.loads(raw)
        assert "workflow_state" not in attrs
        other_before = json.loads(before_attrs[rid])
        for key, val in other_before.items():
            if key != "workflow_state":
                assert attrs[key] == val
        row = migrated_conn.execute(
            "SELECT updated_at, workflow_state FROM entities WHERE id = ?", (rid,)
        ).fetchone()
        assert row["updated_at"] == "2026-12-11T08:00:00Z"

    for lid in listed_ids:
        row = migrated_conn.execute(
            "SELECT * FROM entities WHERE id = ?", (lid,)
        ).fetchone()
        assert row is not None

    for r in db_before:
        rid = r["id"]
        after = migrated_conn.execute(
            "SELECT workflow_state FROM entities WHERE id = ?", (rid,)
        ).fetchone()
        assert after["workflow_state"] == r["workflow_state"]

    assert _fts_snapshot(migrated_conn) == fts_before

    second = run_sweep(migrated_conn, dry_run=False, now="2026-12-11T09:00:00Z")
    assert second["counts"]["removed"] == 0
    assert {e["id"] for e in second["listed"]} == listed_ids

    restore(migrated_conn, apply_report, dry_run=False)
    for rid in removable_ids:
        raw = migrated_conn.execute(
            "SELECT attributes, updated_at FROM entities WHERE id = ?", (rid,)
        ).fetchone()
        restored = json.loads(raw["attributes"])
        expected = json.loads(before_attrs[rid])
        assert restored == expected


def test_restore_uses_json_set_preserves_sibling_keys(
    migrated_conn: sqlite3.Connection,
) -> None:
    eid = "todo:ws-restore-siblings"
    attrs = {"k": 1, "nested": {"x": "y"}, "list": [1, 2]}
    insert_entity(
        migrated_conn,
        entity_id=eid,
        entity_type="todo",
        name="restore siblings",
        workflow_state="open",
        attributes=json.dumps({**attrs, "workflow_state": "open"}),
    )
    report = run_sweep(migrated_conn, dry_run=False, now="2026-12-11T10:00:00Z")
    raw = migrated_conn.execute(
        "SELECT attributes FROM entities WHERE id = ?", (eid,)
    ).fetchone()["attributes"]
    after_sweep = json.loads(raw)
    assert "workflow_state" not in after_sweep
    assert after_sweep == attrs

    restore(
        migrated_conn,
        report,
        dry_run=False,
    )
    raw_after = migrated_conn.execute(
        "SELECT attributes FROM entities WHERE id = ?", (eid,)
    ).fetchone()["attributes"]
    restored = json.loads(raw_after)
    assert restored["workflow_state"] == "open"
    assert restored["k"] == 1
    assert restored["nested"] == {"x": "y"}
    assert restored["list"] == [1, 2]


def test_restore_skips_non_object_attributes(migrated_conn: sqlite3.Connection) -> None:
    eid = "todo:ws-restore-array"
    insert_entity(
        migrated_conn,
        entity_id=eid,
        entity_type="todo",
        name="bad attrs",
        workflow_state="open",
        attributes=json.dumps([]),
    )
    report = {
        "run_at": "2026-12-11T10:00:00Z",
        "removed": [
            {
                "id": eid,
                "removed_value": "open",
                "updated_at_before": "2026-01-01T00:00:00Z",
            }
        ],
    }
    out = restore(migrated_conn, report, dry_run=False)
    assert out["skipped"] == [{"id": eid, "reason": "attributes_not_object"}]
    raw = migrated_conn.execute(
        "SELECT attributes FROM entities WHERE id = ?", (eid,)
    ).fetchone()["attributes"]
    assert json.loads(raw) == []


def test_restore_skips_malformed_attributes_json(migrated_conn: sqlite3.Connection) -> None:
    eid = "todo:ws-restore-malformed"
    insert_entity(
        migrated_conn,
        entity_id=eid,
        entity_type="todo",
        name="bad json",
        workflow_state="open",
        attributes="{}",
    )
    migrated_conn.execute(
        "UPDATE entities SET attributes = ? WHERE id = ?",
        ("not-json{", eid),
    )
    migrated_conn.commit()
    out = restore(
        migrated_conn,
        {
            "run_at": "2026-12-11T10:00:00Z",
            "removed": [
                {
                    "id": eid,
                    "removed_value": "open",
                    "updated_at_before": "2026-01-01T00:00:00Z",
                }
            ],
        },
        dry_run=False,
    )
    assert out["skipped"] == [{"id": eid, "reason": "attributes_not_object"}]
    assert migrated_conn.execute(
        "SELECT attributes FROM entities WHERE id = ?", (eid,)
    ).fetchone()["attributes"] == "not-json{"
