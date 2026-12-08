"""Idempotency-key lookup for continue-path ``POST /threads/send`` (inc7).

Thread mint keys remain on ``threads.idempotency_key`` (create_thread / new_slug
send). Continue-path sends record ``(idempotency_key → turn)`` in the same
write transaction as the turn insert so a committed turn always has its key row.

Classify-by-key read (``GET /turns/by-number?idempotency_key=``): **200** with
the turn means landed; **404** means not landed; any other response means unknown.
"""

from __future__ import annotations

import hashlib
import sqlite3
from typing import Any

from .connection import connect, now
from .thread_idempotency import thread_id_for_idempotency_key

SEND_IDEM_PLACEHOLDER_TURN_ID = -1


def body_sha256(body: str) -> str:
    return hashlib.sha256(body.encode("utf-8")).hexdigest()


def _row_for_send_key(conn: sqlite3.Connection, key: str) -> dict[str, Any] | None:
    row = conn.execute(
        "SELECT idempotency_key, thread, turn_id, body_sha256, created_at "
        "FROM send_idempotency_keys WHERE idempotency_key = ? LIMIT 1",
        (key,),
    ).fetchone()
    return None if row is None else dict(row)


def turn_row_by_id(conn: sqlite3.Connection, turn_id: int) -> dict[str, Any] | None:
    row = conn.execute(
        "SELECT * FROM turns WHERE id = ? LIMIT 1", (turn_id,)
    ).fetchone()
    return None if row is None else dict(row)


def _turn1_for_thread(
    conn: sqlite3.Connection, thread_id: str
) -> dict[str, Any] | None:
    row = conn.execute(
        "SELECT * FROM turns WHERE thread = ? AND turn_number = 1 LIMIT 1",
        (thread_id,),
    ).fetchone()
    return None if row is None else dict(row)


def committed_turn_for_idempotency_key_conn(
    conn: sqlite3.Connection, key: str
) -> dict[str, Any] | None:
    """Return a landed turn for ``key`` when recorded (continue or thread-mint path)."""
    mapped = _row_for_send_key(conn, key)
    if mapped is not None:
        tid = int(mapped["turn_id"])
        if tid > SEND_IDEM_PLACEHOLDER_TURN_ID:
            turn = turn_row_by_id(conn, tid)
            if turn is not None:
                return turn
    mint_thread = thread_id_for_idempotency_key(conn, key)
    if mint_thread is not None:
        return _turn1_for_thread(conn, mint_thread)
    return None


def committed_turn_for_send_key(key: str) -> tuple[dict[str, Any], str] | None:
    """Return ``(turn_row, body_sha256)`` when this continue key is already landed."""
    with connect() as conn:
        turn = committed_turn_for_idempotency_key_conn(conn, key)
        if turn is None:
            return None
        mapped = _row_for_send_key(conn, key)
        if (
            mapped is not None
            and int(mapped["turn_id"]) > SEND_IDEM_PLACEHOLDER_TURN_ID
        ):
            digest = str(mapped["body_sha256"])
        else:
            digest = body_sha256(str(turn.get("body") or ""))
        return turn, digest


def begin_send_idempotency_claim(
    conn: sqlite3.Connection,
    *,
    idempotency_key: str,
    thread: str,
    body: str,
) -> tuple[int, str, int] | None:
    """Claim ``idempotency_key`` in ``conn`` or return an already-landed turn."""
    landed = committed_turn_for_idempotency_key_conn(conn, idempotency_key)
    if landed is not None:
        return (
            int(landed["id"]),
            str(landed["created_at"]),
            int(landed["turn_number"]),
        )
    digest = body_sha256(body)
    try:
        conn.execute(
            "INSERT INTO send_idempotency_keys "
            "(idempotency_key, thread, turn_id, body_sha256, created_at) "
            "VALUES (?, ?, ?, ?, ?)",
            (
                idempotency_key,
                thread,
                SEND_IDEM_PLACEHOLDER_TURN_ID,
                digest,
                now(),
            ),
        )
    except sqlite3.IntegrityError:
        landed = committed_turn_for_idempotency_key_conn(conn, idempotency_key)
        if landed is None:
            raise
        return (
            int(landed["id"]),
            str(landed["created_at"]),
            int(landed["turn_number"]),
        )
    return None


def finalize_send_idempotency_claim(
    conn: sqlite3.Connection,
    *,
    idempotency_key: str,
    turn_id: int,
    body: str,
) -> None:
    """Bind a placeholder claim to ``turn_id``; no-op when the key already landed."""
    mapped = _row_for_send_key(conn, idempotency_key)
    if mapped is not None and int(mapped["turn_id"]) > SEND_IDEM_PLACEHOLDER_TURN_ID:
        return
    digest = body_sha256(body)
    conn.execute(
        "UPDATE send_idempotency_keys SET turn_id = ?, body_sha256 = ? "
        "WHERE idempotency_key = ? AND turn_id = ?",
        (turn_id, digest, idempotency_key, SEND_IDEM_PLACEHOLDER_TURN_ID),
    )


def replay_continue_send_idempotency(
    *,
    idempotency_key: str,
    thread: str,
    body: str,
) -> dict[str, Any] | None:
    """Return the committed turn when this key already landed (replay; body ignored)."""
    del thread, body
    with connect() as conn:
        return committed_turn_for_idempotency_key_conn(conn, idempotency_key)


def lookup_write_by_idempotency_key(
    key: str,
) -> tuple[dict[str, Any], str] | None:
    """Read-path classify: landed turn + body digest, or None when not landed."""
    return committed_turn_for_send_key(key)
