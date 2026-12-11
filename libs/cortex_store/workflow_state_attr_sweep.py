"""One-time removal of redundant ``attributes.workflow_state`` copies (todo:cortex-workflow-state-one-home)."""

from __future__ import annotations

import argparse
import datetime
import json
import sqlite3
import sys
from pathlib import Path
from typing import Any

from universal_logging import get_logger

from .db import _CORTEX_DB, json_encode, query

logger = get_logger("cortex-api.workflow_state_attr_sweep")


def _utc_now(now: str | None = None) -> str:
    if now is not None:
        return now
    return datetime.datetime.now(datetime.UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _decode_attributes(raw: object) -> dict[str, Any] | None:
    if raw is None:
        return None
    if isinstance(raw, dict):
        return dict(raw)
    if isinstance(raw, str):
        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError:
            return None
        return dict(parsed) if isinstance(parsed, dict) else None
    return None


def _attributes_json_type(conn: sqlite3.Connection, attributes: object) -> str | None:
    try:
        row = conn.execute(
            "SELECT json_type(?) AS t",
            (attributes if isinstance(attributes, str) else json_encode(attributes),),
        ).fetchone()
    except sqlite3.OperationalError:
        return None
    if row is None:
        return None
    return row["t"]


def _workflow_state_key_absent(conn: sqlite3.Connection, attributes: object) -> bool:
    row = conn.execute(
        "SELECT json_type(?, '$.workflow_state') AS t",
        (attributes if isinstance(attributes, str) else json_encode(attributes),),
    ).fetchone()
    return row is not None and row["t"] is None


def _row_removable_from_json_types(row: sqlite3.Row) -> bool:
    """Classify using SQL json_type helpers on the live row."""
    wf_type = row["wf_type"]
    if wf_type == "null":
        return True
    if wf_type == "text":
        column = row["workflow_state"]
        if column is None:
            return False
        copy_val = row["copy_text"]
        return copy_val is not None and str(copy_val) == str(column)
    return False


def classify(
    conn: sqlite3.Connection,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Split carrying rows into removable copies and listed (left unchanged) rows."""
    rows = conn.execute(
        """
        SELECT id, type, workflow_state, attributes, updated_at,
               json_type(attributes, '$.workflow_state') AS wf_type,
               json_extract(attributes, '$.workflow_state') AS copy_text
        FROM entities
        WHERE json_type(attributes, '$.workflow_state') IS NOT NULL
        ORDER BY id
        """
    ).fetchall()
    removed: list[dict[str, Any]] = []
    listed: list[dict[str, Any]] = []
    for row in rows:
        attrs = _decode_attributes(row["attributes"])
        copy_val = attrs.get("workflow_state") if attrs else None
        base = {
            "id": row["id"],
            "type": row["type"],
            "column": row["workflow_state"],
            "updated_at": row["updated_at"],
        }
        if _row_removable_from_json_types(row):
            removed.append(
                {
                    **base,
                    "removed_value": copy_val,
                    "updated_at_before": row["updated_at"],
                }
            )
        else:
            listed.append({**base, "copy": copy_val})
    return removed, listed


def run_sweep(
    conn: sqlite3.Connection,
    *,
    dry_run: bool = True,
    now: str | None = None,
    db_path: str | None = None,
) -> dict[str, Any]:
    """Remove agreeing/null ``attributes.workflow_state`` keys; report listed mismatches."""
    run_at = _utc_now(now)
    path = db_path or str(_CORTEX_DB)
    removed_plan, listed = classify(conn)
    carrying_before = len(removed_plan) + len(listed)
    report: dict[str, Any] = {
        "run_at": run_at,
        "dry_run": dry_run,
        "db_path": path,
        "removed": removed_plan,
        "listed": listed,
        "counts": {
            "removed": len(removed_plan),
            "listed": len(listed),
            "carrying_before": carrying_before,
        },
    }
    if dry_run:
        return report

    conn.execute("BEGIN IMMEDIATE")
    try:
        for entry in removed_plan:
            entity_id = str(entry["id"])
            row_rows = query(
                conn,
                "SELECT attributes FROM entities WHERE id = ?",
                (entity_id,),
            )
            if not row_rows:
                raise RuntimeError(f"entity vanished during sweep: {entity_id}")
            attrs = _decode_attributes(row_rows[0]["attributes"])
            if attrs is None or "workflow_state" not in attrs:
                raise RuntimeError(
                    f"workflow_state key absent during sweep: {entity_id}"
                )
            del attrs["workflow_state"]
            cur = conn.execute(
                "UPDATE entities SET attributes = ?, updated_at = ? WHERE id = ?",
                (json_encode(attrs), run_at, entity_id),
            )
            if cur.rowcount != 1:
                raise RuntimeError(
                    f"UPDATE affected {cur.rowcount} rows for {entity_id}"
                )
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    return report


def restore(
    conn: sqlite3.Connection,
    report: dict[str, Any],
    *,
    dry_run: bool = True,
) -> dict[str, Any]:
    """Put removed copies back for rows that no longer carry the key."""
    run_at = str(report.get("run_at", ""))
    restored: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []
    pending: list[tuple[str, str, str | None, str | None, object]] = []
    for entry in report.get("removed", []):
        if not isinstance(entry, dict):
            continue
        entity_id = str(entry["id"])
        rows = query(
            conn,
            "SELECT attributes, updated_at FROM entities WHERE id = ?",
            (entity_id,),
        )
        if not rows:
            skipped.append({"id": entity_id, "reason": "missing_row"})
            continue
        raw_attributes = rows[0]["attributes"]
        if _attributes_json_type(conn, raw_attributes) != "object":
            skipped.append({"id": entity_id, "reason": "attributes_not_object"})
            continue
        if not _workflow_state_key_absent(conn, raw_attributes):
            skipped.append({"id": entity_id, "reason": "key_present"})
            continue
        restored_value = entry.get("removed_value")
        value_json = json.dumps(restored_value, sort_keys=True, separators=(",", ":"))
        updated_at_before = entry.get("updated_at_before")
        current_updated = rows[0]["updated_at"]
        pending.append(
            (entity_id, value_json, updated_at_before, current_updated, raw_attributes)
        )
        restored.append({"id": entity_id, "dry_run": dry_run})

    if dry_run:
        return {"restored": restored, "skipped": skipped, "dry_run": True}

    conn.execute("BEGIN IMMEDIATE")
    try:
        for (
            entity_id,
            value_json,
            updated_at_before,
            current_updated,
            raw_attributes,
        ) in pending:
            new_updated = (
                updated_at_before
                if current_updated == run_at and updated_at_before is not None
                else current_updated
            )
            conn.execute(
                "UPDATE entities SET attributes = json_set(?, '$.workflow_state', json(?)), "
                "updated_at = ? WHERE id = ?",
                (raw_attributes, value_json, new_updated, entity_id),
            )
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    return {"restored": restored, "skipped": skipped, "dry_run": False}


def _write_report(path: Path, report: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(report, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )


def main(argv: list[str] | None = None) -> int:
    """CLI entry: dry-run by default; ``--apply`` mutates; ``--restore`` reverts a report."""
    parser = argparse.ArgumentParser(
        description="Remove redundant attributes.workflow_state copies from cortex.db",
    )
    parser.add_argument(
        "--db", type=Path, default=_CORTEX_DB, help="Path to cortex SQLite DB"
    )
    parser.add_argument(
        "--report", type=Path, help="JSON report output path (required for sweep)"
    )
    parser.add_argument(
        "--apply",
        action="store_true",
        help="Write changes (default is dry run)",
    )
    parser.add_argument(
        "--restore",
        type=Path,
        metavar="REPORT",
        help="Restore removed keys from a prior apply report",
    )
    args = parser.parse_args(argv)
    db_path = args.db.expanduser().resolve()
    if not db_path.is_file():
        print(f"database not found: {db_path}", file=sys.stderr)
        return 2

    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        if args.restore is not None:
            report_data = json.loads(args.restore.read_text(encoding="utf-8"))
            out = restore(conn, report_data, dry_run=not args.apply)
            print(json.dumps(out, indent=2))
            return 0

        if args.report is None:
            print("--report PATH is required for sweep runs", file=sys.stderr)
            return 2
        report = run_sweep(
            conn,
            dry_run=not args.apply,
            db_path=str(db_path),
        )
        _write_report(args.report, report)
        logger.info(
            "workflow_state attribute sweep dry_run=%s removed=%d listed=%d",
            report["dry_run"],
            report["counts"]["removed"],
            report["counts"]["listed"],
        )
        return 0
    finally:
        conn.close()


if __name__ == "__main__":
    raise SystemExit(main())
