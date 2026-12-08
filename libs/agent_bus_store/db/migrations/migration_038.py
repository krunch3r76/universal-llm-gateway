"""migration_038: durable send idempotency keys for continue-path POST /threads/send (inc7)."""

from __future__ import annotations

import sqlite3

MIGRATION_ID = "migration_038"


def run(conn: sqlite3.Connection) -> None:
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS send_idempotency_keys (
            idempotency_key TEXT PRIMARY KEY,
            thread TEXT NOT NULL,
            turn_id INTEGER NOT NULL,
            body_sha256 TEXT NOT NULL,
            created_at TEXT NOT NULL
        )
        """
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_send_idempotency_thread "
        "ON send_idempotency_keys(thread)"
    )
