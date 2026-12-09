"""Turn CRUD operations."""

from __future__ import annotations

import os
import sqlite3
from datetime import datetime
from typing import Any

from agent_seat.registry import normalize_bus_address

from ..recipients import (
    is_same_seat_memo_note,
    recipient_in_clause,
    sender_auto_mark_clause,
    turn_mark_read_eligible,
)
from .connection import _db_path, connect, now, write_connect
from .endpoint_wake_ledger import skip_pending_wakes_on_pair_mark_read
from .threads import _next_auto_id


def mark_turn_ids_read_for_seat(
    conn: sqlite3.Connection,
    *,
    seat: str,
    by_thread: dict[str, list[int]],
    ts: str | None = None,
) -> int:
    """Stamp ``read_at`` and skip maestro/web pending wakes in one transaction."""
    stamp = ts if ts is not None else now()
    marked = 0
    for thread_id, turn_ids in by_thread.items():
        if not turn_ids:
            continue
        placeholders = ",".join("?" * len(turn_ids))
        cur = conn.execute(
            f"UPDATE turns SET read_at = ? WHERE id IN ({placeholders}) "
            f"AND read_at IS NULL",
            [stamp, *turn_ids],
        )
        if cur.rowcount <= 0:
            continue
        skip_pending_wakes_on_pair_mark_read(
            thread_id=thread_id,
            seat=seat,
            turn_ids=turn_ids,
            conn=conn,
            now=stamp,
        )
        marked += int(cur.rowcount)
    return marked


class SlugExists(Exception):  # noqa: N818
    """Raised when strict_slug=True and the requested slug is already taken."""

    def __init__(self, slug: str, existing_thread_id: str) -> None:
        self.slug = slug
        self.existing_thread_id = existing_thread_id
        super().__init__(f"Slug {slug!r} already exists on thread {existing_thread_id}")


class UnreadTurnsExist(Exception):  # noqa: N818
    """Raised when after_turn check finds unread turns addressed to the poster."""

    def __init__(
        self,
        unread: list[dict[str, Any]],
        *,
        latest_turn_number: int = 0,
        provided_after_turn: int | None = None,
    ) -> None:
        self.unread = unread
        self.latest_turn_number = latest_turn_number
        self.provided_after_turn = provided_after_turn
        super().__init__(f"{len(unread)} unread turn(s) exist")

    def to_detail(self) -> dict[str, Any]:
        return {
            "error": "unread_turns_exist",
            "message": "Read all turns addressed to you before posting",
            "unread_turns": self.unread,
            "latest_turn_number": self.latest_turn_number,
            "provided_after_turn": self.provided_after_turn,
        }


class FirstTurnAuthorConflict(Exception):  # noqa: N818
    """Turn 1 exists but was written by a different ``from_agent``."""

    def __init__(self, *, thread: str, existing_from: str, from_agent: str) -> None:
        self.thread = thread
        self.existing_from = existing_from
        self.from_agent = from_agent
        super().__init__(
            f"turn 1 on thread {thread} belongs to {existing_from}, not {from_agent}"
        )

    def to_detail(self) -> dict[str, Any]:
        return {
            "error": "first_turn_author_conflict",
            "reason": "first_turn_author_conflict",
            "message": (
                "Turn 1 on this idempotency key was written by a different agent"
            ),
            "thread_id": self.thread,
            "existing_from": self.existing_from,
            "from_agent": self.from_agent,
        }


class TurnAlreadyAcknowledged(Exception):  # noqa: N818
    """Raised when attempting to modify a turn whose read_at is already set."""

    def __init__(
        self,
        *,
        read_at: str | None = None,
        thread: str | None = None,
        turn_number: int | None = None,
    ) -> None:
        self.read_at = read_at
        self.thread = thread
        self.turn_number = turn_number
        super().__init__("Turn already acknowledged")

    def to_detail(self, *, action: str = "modify") -> dict[str, Any]:
        message = (
            "Turn already acknowledged - cannot modify"
            if action == "modify"
            else "Turn already acknowledged - use force=true to delete"
        )
        detail: dict[str, Any] = {
            "error": "turn_already_acknowledged",
            "message": message,
        }
        if self.read_at is not None:
            detail["read_at"] = self.read_at
        if self.thread is not None:
            detail["thread"] = self.thread
        if self.turn_number is not None:
            detail["turn_number"] = self.turn_number
        return detail


# ── Attachment helpers ───────────────────────────────────────────────


def _insert_attachments(
    conn: sqlite3.Connection,
    turn_id: int,
    attachments: list[dict[str, Any]],
) -> None:
    """Insert attachment metadata rows for a turn within an existing transaction."""
    for att in attachments:
        conn.execute(
            "INSERT INTO turn_attachments "
            "(turn_id, filename, path, mime_type, size_bytes, sha256) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (
                turn_id,
                att["filename"],
                att["path"],
                att.get("mime_type"),
                att.get("size_bytes"),
                att.get("sha256"),
            ),
        )


def _get_attachments_for_turns(
    conn: sqlite3.Connection, turn_ids: list[int]
) -> dict[int, list[dict[str, Any]]]:
    """Fetch attachments grouped by turn_id."""
    if not turn_ids:
        return {}
    placeholders = ",".join("?" for _ in turn_ids)
    rows = conn.execute(
        f"SELECT * FROM turn_attachments WHERE turn_id IN ({placeholders})",
        turn_ids,
    ).fetchall()
    grouped: dict[int, list[dict[str, Any]]] = {}
    for r in rows:
        d = dict(r)
        grouped.setdefault(d["turn_id"], []).append(d)
    return grouped


# ── Turn CRUD ────────────────────────────────────────────────────────


def get_turn_by_notice_closeout_key(
    *, thread: str, from_agent: str, notice_closeout_key: str
) -> dict[str, Any] | None:
    """Fetch the durable closeout turn for idempotent replay."""
    with connect() as conn:
        row = conn.execute(
            "SELECT * FROM turns WHERE thread=? AND from_agent=? "
            "AND notice_closeout_key=? LIMIT 1",
            (thread, from_agent, notice_closeout_key),
        ).fetchone()
    return dict(row) if row is not None else None


def _existing_first_turn(
    row: sqlite3.Row, *, thread: str, from_agent: str
) -> tuple[int, str, int, bool]:
    """Return a committed turn 1, or raise when ``from_agent`` does not match."""
    existing_from = str(row["from_agent"])
    if existing_from != from_agent:
        raise FirstTurnAuthorConflict(
            thread=thread, existing_from=existing_from, from_agent=from_agent
        )
    return int(row["id"]), str(row["created_at"]), int(row["turn_number"]), True


def _shadow_hook_after_reopen_from_closed(*, thread_id: str) -> None:
    """Fail-open shadow ledger hook after a closed thread was reopened and committed."""
    try:
        from .seat_ledger import shadow_hook_thread_reopen

        shadow_hook_thread_reopen(thread_id=thread_id)
    except Exception:
        from .seat_ledger import _record_shadow_hook_error

        _record_shadow_hook_error(where="reopen_turn", thread_id=thread_id)


def insert_turn(
    *,
    thread: str,
    from_agent: str,
    to_agent: str,
    subject: str,
    body: str,
    status: str = "open",
    thread_slug: str | None = None,
    after_turn: int | None = None,
    supersedes_turn: int | None = None,
    attachments: list[dict[str, Any]] | None = None,
    on_behalf: bool = False,
    idempotent_first_turn: bool = False,
    attested_by: str | None = None,
    user_agent: str | None = None,
    from_agent_id: str | None = None,
    send_idempotency_key: str | None = None,
) -> tuple[int, str, int, bool]:
    """Returns (turn_id, created_at, turn_number, claimed_existing).

    Raises UnreadTurnsExist if after_turn is provided and unread turns
    addressed to from_agent exist after that turn number.

    When ``idempotent_first_turn`` is set, turn 1 is claimed inside this
    write transaction: a committed row is returned as-is, otherwise the
    insert uses ``turn_number=1``. ``UNIQUE(thread, turn_number)`` makes a
    concurrent claimer select the winner instead of appending turn 2. A
    missing turn 1 (mint succeeded, insert failed) is inserted here — the
    key is not wedged.
    """
    ts = now()
    thread_reopened_from_closed = False
    early_existing: tuple[int, str, int, bool] | None = None
    idem_replay_landed = False
    idem_placeholder_inserted = False
    turn_id = 0
    turn_number = 0
    with write_connect() as conn:
        row = conn.execute(
            "SELECT id, status, bus_lifecycle_state FROM threads WHERE id = ?",
            (thread,),
        ).fetchone()
        if row is None:
            slug = thread_slug or thread
            if thread.isdigit():
                actual_id = thread
            else:
                actual_id = _next_auto_id(conn)
            conn.execute(
                "INSERT INTO threads (id, slug, created_at, updated_at) "
                "VALUES (?, ?, ?, ?)",
                (actual_id, slug, ts, ts),
            )
            thread = actual_id
            row = conn.execute(
                "SELECT id, status, bus_lifecycle_state FROM threads WHERE id = ?",
                (thread,),
            ).fetchone()

        if idempotent_first_turn:
            existing_turn1 = conn.execute(
                "SELECT id, created_at, turn_number, from_agent FROM turns "
                "WHERE thread = ? AND turn_number = 1 LIMIT 1",
                (thread,),
            ).fetchone()
            if existing_turn1 is not None:
                early_existing = _existing_first_turn(
                    existing_turn1, thread=thread, from_agent=from_agent
                )

        if send_idempotency_key is not None and early_existing is None:
            from .send_idempotency import begin_send_idempotency_claim

            claimed = begin_send_idempotency_claim(
                conn,
                idempotency_key=send_idempotency_key,
                thread=thread,
                body=body,
            )
            if claimed is not None:
                turn_id, ts, turn_number = claimed
                early_existing = (turn_id, ts, turn_number, True)
                idem_replay_landed = True
            else:
                idem_placeholder_inserted = True

        if not idem_replay_landed and row is not None:
            if row["status"] == "closed":
                # Replying to a closed thread reopens it — matches session-close protocol.
                thread_reopened_from_closed = True
                conn.execute(
                    "UPDATE threads SET status = 'active', updated_at = ? WHERE id = ?",
                    (ts, thread),
                )
                # Advance lifecycle state when the closed thread is lifecycle-managed
                # and currently in a terminal state.
                from .lifecycle import TERMINAL_STATES, _transition_lifecycle_state

                lifecycle = row["bus_lifecycle_state"]
                if lifecycle in TERMINAL_STATES:
                    _transition_lifecycle_state(conn, thread, "active", "reopen")
            else:
                # First turn posted to an admitted thread activates it — the delivery
                # path from Stargate hits this when it POSTs the pipeline result turn.
                lifecycle = row["bus_lifecycle_state"]
                if lifecycle == "admitted":
                    from .lifecycle import _transition_lifecycle_state

                    _transition_lifecycle_state(conn, thread, "active", "turn_posted")

        if supersedes_turn is not None:
            target = conn.execute(
                "SELECT id FROM turns WHERE id = ? AND thread = ?",
                (supersedes_turn, thread),
            ).fetchone()
            if target is None:
                raise ValueError(
                    f"supersedes_turn {supersedes_turn} does not exist in thread {thread}"
                )

        if early_existing is None:
            max_row = conn.execute(
                "SELECT MAX(turn_number) AS max_tn FROM turns WHERE thread = ?",
                (thread,),
            ).fetchone()
            latest_turn_number = max_row["max_tn"] or 0

            if after_turn is not None and not on_behalf:
                # Mirror get_turns inbox semantics (legacy short to_agent slugs included).
                include_team = from_agent != "kaywan"
                inbox_clause, inbox_params = recipient_in_clause(
                    from_agent, include_team=include_team
                )
                unread_rows = conn.execute(
                    f"SELECT id, turn_number, subject FROM turns "
                    f"WHERE thread = ? AND {inbox_clause} "
                    f"AND turn_number > ? AND read_at IS NULL",
                    (thread, *inbox_params, after_turn),
                ).fetchall()
                if unread_rows:
                    raise UnreadTurnsExist(
                        [dict(r) for r in unread_rows],
                        latest_turn_number=latest_turn_number,
                        provided_after_turn=after_turn,
                    )

            turn_number = 1 if idempotent_first_turn else latest_turn_number + 1

            from ..notice_closeout_dedupe import notice_closeout_key_for_send

            notice_key = notice_closeout_key_for_send(
                from_agent=from_agent, subject=subject, body=body
            )
            if notice_key is not None:
                existing_closeout = conn.execute(
                    "SELECT id, created_at, turn_number, from_agent FROM turns "
                    "WHERE thread=? AND from_agent=? AND notice_closeout_key=? LIMIT 1",
                    (thread, from_agent, notice_key),
                ).fetchone()
                if existing_closeout is not None:
                    early_existing = _existing_first_turn(
                        existing_closeout, thread=thread, from_agent=from_agent
                    )

            if early_existing is None:
                read_at: str | None = None
                if normalize_bus_address(from_agent) == normalize_bus_address(to_agent):
                    if not is_same_seat_memo_note(
                        seat=from_agent,
                        from_agent=from_agent,
                        to_agent=to_agent,
                        subject=subject,
                    ):
                        read_at = ts

                try:
                    cur = conn.execute(
                        "INSERT INTO turns "
                        "(thread, turn_number, from_agent, to_agent, subject, body, "
                        "status, supersedes_turn, created_at, read_at, attested_by, user_agent, "
                        "notice_closeout_key, from_agent_id) "
                        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                        (
                            thread,
                            turn_number,
                            from_agent,
                            to_agent,
                            subject,
                            body,
                            status,
                            supersedes_turn,
                            ts,
                            read_at,
                            attested_by,
                            user_agent,
                            notice_key,
                            from_agent_id,
                        ),
                    )
                except sqlite3.IntegrityError:
                    if notice_key is not None:
                        raced_closeout = conn.execute(
                            "SELECT id, created_at, turn_number, from_agent FROM turns "
                            "WHERE thread=? AND from_agent=? AND notice_closeout_key=? LIMIT 1",
                            (thread, from_agent, notice_key),
                        ).fetchone()
                        if raced_closeout is not None:
                            early_existing = _existing_first_turn(
                                raced_closeout, thread=thread, from_agent=from_agent
                            )
                    if early_existing is None:
                        if not idempotent_first_turn:
                            raise
                        raced = conn.execute(
                            "SELECT id, created_at, turn_number, from_agent FROM turns "
                            "WHERE thread = ? AND turn_number = 1 LIMIT 1",
                            (thread,),
                        ).fetchone()
                        if raced is None:
                            raise
                        early_existing = _existing_first_turn(
                            raced, thread=thread, from_agent=from_agent
                        )

                if early_existing is None:
                    if supersedes_turn is not None:
                        conn.execute(
                            "UPDATE turns SET status = 'superseded' WHERE id = ?",
                            (supersedes_turn,),
                        )

                    conn.execute(
                        "UPDATE threads SET updated_at = ? WHERE id = ?", (ts, thread)
                    )

                    if cur.lastrowid is None:
                        raise RuntimeError(
                            "Failed to insert turn: sqlite returned no row id"
                        )

                    turn_id = cur.lastrowid
                    if attachments:
                        _insert_attachments(conn, turn_id, attachments)

                    if send_idempotency_key is not None:
                        from .send_idempotency import finalize_send_idempotency_claim

                        finalize_send_idempotency_claim(
                            conn,
                            idempotency_key=send_idempotency_key,
                            turn_id=turn_id,
                            body=body,
                        )

                    from .hop_precedence import apply_hop_precedence_on_turn_send

                    apply_hop_precedence_on_turn_send(
                        conn,
                        thread_id=thread,
                        turn_id=turn_id,
                        subject=subject,
                        body=body,
                        updated_at=ts,
                    )

        if (
            early_existing is not None
            and send_idempotency_key is not None
            and idem_placeholder_inserted
            and not idem_replay_landed
        ):
            from .send_idempotency import (
                finalize_send_idempotency_claim,
                turn_row_by_id,
            )

            existing_turn_id = int(early_existing[0])
            existing_row = turn_row_by_id(conn, existing_turn_id)
            finalize_body = (
                str(existing_row.get("body") or "")
                if existing_row is not None
                else body
            )
            finalize_send_idempotency_claim(
                conn,
                idempotency_key=send_idempotency_key,
                turn_id=existing_turn_id,
                body=finalize_body,
            )

    if early_existing is not None:
        if thread_reopened_from_closed:
            _shadow_hook_after_reopen_from_closed(thread_id=thread)
        return early_existing

    from ..orphan_demote import maybe_demote_orphans_after_insert

    maybe_demote_orphans_after_insert(
        thread_id=thread,
        from_agent=from_agent,
        subject=subject,
        turn_id=turn_id,
    )
    # A′ alarm lifecycle join — seat speech clears seat-keyed open quiet alarms.
    # Lazy import: quiet_sweep imports insert_turn for alarm actuation.
    from ..quiet_sweep import discharge_quiet_alarms_on_seat_turn

    discharge_quiet_alarms_on_seat_turn(
        thread_id=thread,
        from_agent=from_agent,
        created_at=ts,
    )
    from ..events.turn_created import emit_turn_created

    emit_turn_created(
        thread=thread,
        turn_id=turn_id,
        turn_number=turn_number,
        from_agent=from_agent,
        to_agent=to_agent,
        subject=subject,
        created_at=ts,
    )
    from claude_bundles.cse_session_obligations import maybe_mirror_protocol_turn

    maybe_mirror_protocol_turn(
        thread=thread,
        turn_id=turn_id,
        turn_number=turn_number,
        created_at=ts,
        body=body,
    )
    # Lazy: the trigger reads back through this module (get_turns).
    from ..continuity_consolidate_trigger import maybe_enqueue_continuity_consolidate

    maybe_enqueue_continuity_consolidate(
        thread_id=thread, turn_number=turn_number, subject=subject
    )
    if thread_reopened_from_closed:
        _shadow_hook_after_reopen_from_closed(thread_id=thread)
    return turn_id, ts, turn_number, False


def get_turns(
    *,
    thread: str | None = None,
    to: str | None = None,
    unread: bool = False,
    status: str | None = None,
    last: int | None = None,
    compact: bool = False,
    mark_read: bool = False,
    mark_read_seat: str | None = None,
    include_superseded: bool = False,
    after_turn: int | None = None,
    mark_read_limit: int | None = None,
) -> list[dict[str, Any]]:
    """List turns, optionally stamping read_at for the caller's seat.

    ``mark_read_limit`` caps how many leading rows (result order) may be
    marked. The ``after_turn`` route fetches one extra probe row to detect
    truncation; that probe stays unread when the limit is the page size.
    Rows past the limit are still returned so the caller can see the probe.
    """
    # include_superseded default mirrors the HTTP route's Query(False) — the route
    # is the single source of truth for this contract (F5). Superseded turns are
    # excluded from the normal fetch/mark-read path; mark-closed-read passes
    # include_superseded=True explicitly to sweep them on thread close.
    #
    # after_turn (row-9): when set, filter turn_number > after_turn and page ASC
    # so callers can walk forward from a cursor. Tip fetches (after_turn omitted)
    # keep DESC. Distinct from POST /turns after_turn unread guard.
    if compact:
        select = (
            "id, thread, turn_number, from_agent, to_agent, subject, status, "
            "supersedes_turn, created_at, read_at, attested_by, user_agent, "
            "from_agent_id, length(body) AS body_chars"
        )
    else:
        select = "*"

    clauses: list[str] = []
    params: list[Any] = []

    if thread is not None:
        clauses.append("thread = ?")
        params.append(thread)
    if to is not None:
        # kaywan is a human seat — only sees 'all' broadcasts, not 'team'.
        # Canonical seat slugs must match legacy stored to_agent values (web, cursor).
        inbox_clause, inbox_params = recipient_in_clause(
            to, include_team=to != "kaywan"
        )
        clauses.append(inbox_clause)
        params.extend(inbox_params)
    if unread:
        clauses.append("read_at IS NULL")
    if status is not None:
        clauses.append("status = ?")
        params.append(status)
    if not include_superseded:
        clauses.append("status != 'superseded'")
    if after_turn is not None:
        clauses.append("turn_number > ?")
        params.append(after_turn)

    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    # Cursor paging needs oldest-first; tip window stays newest-first.
    if after_turn is not None:
        order = "ORDER BY thread, turn_number ASC"
    else:
        order = "ORDER BY thread, turn_number DESC"
    limit = f"LIMIT {last}" if last is not None else ""

    sql = f"SELECT {select} FROM turns {where} {order} {limit}"
    close_candidates: set[str] = set()
    # Pure tip/page reads must not take the write FIFO — hop-successor
    # fetch(last=N) on a busy root otherwise waits behind writers until the
    # MCP relay's 30s budget (friction a:37201). mark_read still needs IMMEDIATE.
    conn_cm = write_connect() if mark_read else connect()
    with conn_cm as conn:
        rows = [dict(row) for row in conn.execute(sql, params).fetchall()]

        read_seat = mark_read_seat if mark_read_seat is not None else to
        if mark_read and read_seat is not None:
            ts = now()
            # Probe rows past mark_read_limit are returned but not stamped.
            mark_window = (
                rows if mark_read_limit is None else rows[: max(mark_read_limit, 0)]
            )
            unread_ids = [
                r["id"]
                for r in mark_window
                if r["read_at"] is None
                and turn_mark_read_eligible(
                    seat=read_seat, to_agent=str(r.get("to_agent") or "")
                )
            ]
            if unread_ids:
                placeholders = ",".join("?" for _ in unread_ids)
                conn.execute(
                    f"UPDATE turns SET read_at = ? WHERE id IN ({placeholders})",
                    [ts, *unread_ids],
                )
                by_thread: dict[str, list[int]] = {}
                for row in mark_window:
                    if row["id"] in unread_ids:
                        by_thread.setdefault(str(row["thread"]), []).append(row["id"])
                for tid, ids in by_thread.items():
                    skip_pending_wakes_on_pair_mark_read(
                        thread_id=tid,
                        seat=read_seat,
                        turn_ids=ids,
                        conn=conn,
                        now=ts,
                    )
                for row in mark_window:
                    if row["read_at"] is None:
                        row["read_at"] = ts
                close_candidates = {
                    r["thread"] for r in mark_window if r["id"] in unread_ids
                }

        if compact:
            for row in rows:
                row["body"] = None
                row["attachments"] = None
        else:
            turn_ids = [r["id"] for r in rows]
            att_map = _get_attachments_for_turns(conn, turn_ids)
            for row in rows:
                row["attachments"] = att_map.get(row["id"])

    if mark_read and close_candidates and read_seat is not None:
        try:
            from agent_bus_store.operator_observability_hooks import (
                after_lane_mark_read,
            )

            for affected in close_candidates:
                after_lane_mark_read(thread_id=affected, seat_agent=read_seat)
        except Exception:
            pass
    for affected in close_candidates:
        _maybe_close_generate_thread_on_read(affected)
    return rows


def get_unread_thread_toc(
    *,
    to: str,
    mark_read: bool = False,
    active_since: datetime | None = None,
    limit: int = 50,
    all_threads: bool = False,
) -> tuple[list[dict[str, Any]], int, int, int, bool]:
    """Recipient-scoped unread inbox digest — enriched, windowed, bounded.

    Returns ``(rows, marked_read, total_unread_threads, total_unread_turns,
    truncated)``. Totals are unwindowed; ``rows`` respect active_since (unless
    ``all_threads``) and ``limit``. Ordered by ``last_activity_at DESC``.
    """
    inbox_clause, inbox_params = recipient_in_clause(to, include_team=to != "kaywan")
    inbox_clause_t2 = inbox_clause.replace("to_agent", "t2.to_agent")
    base_where = (
        f"{inbox_clause} AND turns.read_at IS NULL AND turns.status != 'superseded'"
    )

    totals_sql = f"""
        SELECT
            COUNT(DISTINCT turns.thread) AS total_threads,
            COUNT(*) AS total_turns
        FROM turns
        WHERE {base_where}
    """
    last_subject_sql = f"""
        (SELECT t2.subject FROM turns t2
         WHERE t2.thread = turns.thread AND t2.read_at IS NULL
           AND t2.status != 'superseded' AND {inbox_clause_t2}
         ORDER BY t2.created_at DESC LIMIT 1)
    """
    select_sql = f"""
        SELECT
            turns.thread AS thread,
            th.slug AS slug,
            COUNT(*) AS unread_count,
            MAX(turns.turn_number) AS latest_turn_number,
            {last_subject_sql} AS last_subject,
            MAX(turns.created_at) AS last_activity_at
        FROM turns
        JOIN threads th ON th.id = turns.thread
        WHERE {base_where}
        GROUP BY turns.thread
        ORDER BY last_activity_at DESC
    """
    close_candidates: list[str] = []
    # Same FIFO split as get_turns (a:37201 review A1): pure TOC reads must
    # not wait behind writers; mark_read still needs IMMEDIATE.
    conn_cm = write_connect() if mark_read else connect()
    with conn_cm as conn:
        totals_row = conn.execute(totals_sql, inbox_params).fetchone()
        total_threads = int(totals_row["total_threads"] or 0)
        total_turns = int(totals_row["total_turns"] or 0)

        rows = [
            dict(row)
            for row in conn.execute(
                select_sql, [*inbox_params, *inbox_params]
            ).fetchall()
        ]

        if not all_threads and active_since is not None:
            cutoff = active_since.isoformat()
            rows = [r for r in rows if r["last_activity_at"] >= cutoff]

        truncated = len(rows) > limit
        if limit > 0:
            rows = rows[:limit]

        from .cse_associations import merge_cse_fields
        from .lane_associations import merge_lane_fields

        merge_lane_fields(rows)
        merge_cse_fields(rows)

        marked = 0
        if mark_read:
            ts = now()
            stamp_rows = conn.execute(
                f"SELECT id, thread FROM turns WHERE {base_where}",
                inbox_params,
            ).fetchall()
            by_thread: dict[str, list[int]] = {}
            for stamp_row in stamp_rows:
                by_thread.setdefault(str(stamp_row["thread"]), []).append(
                    int(stamp_row["id"])
                )
            marked = mark_turn_ids_read_for_seat(
                conn, seat=to, by_thread=by_thread, ts=ts
            )
            if marked:
                close_candidates = [str(r["thread"]) for r in rows]
        result = rows, marked, total_threads, total_turns, truncated
    if mark_read and close_candidates:
        try:
            from agent_bus_store.operator_observability_hooks import (
                after_lane_mark_read,
            )

            for thread_id in close_candidates:
                after_lane_mark_read(thread_id=thread_id, seat_agent=to)
        except Exception:
            pass
    for thread_id in close_candidates:
        _maybe_close_generate_thread_on_read(thread_id)
    return result


def get_thread_turn_count(thread: str) -> int:
    """Return turn count for a thread (0 when thread missing or empty)."""
    with connect() as conn:
        row = conn.execute(
            "SELECT COUNT(*) AS cnt FROM turns WHERE thread = ?", (thread,)
        ).fetchone()
        return int(row["cnt"] or 0)


def get_latest_turn_number(thread: str) -> int:
    """Return max turn_number for thread, or 0 when empty."""
    with connect() as conn:
        row = conn.execute(
            "SELECT MAX(turn_number) AS max_tn FROM turns WHERE thread = ?",
            (thread,),
        ).fetchone()
        return int(row["max_tn"] or 0)


def get_latest_turn(thread: str) -> dict[str, Any] | None:
    """Return the head turn for a thread, or None when empty."""
    latest = get_latest_turn_number(thread)
    if latest < 1:
        return None
    return get_turn_by_number(thread, latest)


def get_latest_attested_turn(thread: str, from_agent: str) -> dict[str, Any] | None:
    """Return the newest stored attestation for this house and agent.

    The row must be server-stored, nonempty ``attested_by``, and not
    ``superseded``. An unattested head, another agent's turn, or a blank
    attestation     does not count. The database file is opened only when it already exists;
    a missing path raises ``FileNotFoundError`` and is not created. Other
    ``sqlite3.Error`` and ``OSError`` values propagate so the caller can mark
    the source unavailable.
    """
    house = str(thread or "").strip()
    agent = str(from_agent or "").strip()
    if not house or not agent:
        return None
    path = _db_path()
    if not os.path.isfile(path):
        raise FileNotFoundError(path)
    with connect() as conn:
        row = conn.execute(
            "SELECT * FROM turns WHERE thread = ? AND from_agent = ? "
            "AND attested_by IS NOT NULL AND length(trim(attested_by)) > 0 "
            "AND status != 'superseded' "
            "ORDER BY turn_number DESC LIMIT 1",
            (house, agent),
        ).fetchone()
    if row is None:
        return None
    return dict(row)


def mark_sender_unread_in_thread(
    *,
    thread: str,
    from_agent: str,
    through_turn: int,
) -> int:
    """Mark unread-to-sender turns with turn_number <= through_turn.

    Excludes broadcast ``all`` (global read_at clobber). Does not mark the
    outgoing turn — caller passes through_turn below the new turn number.
    Spares same-seat MEMO/NOTE (shared ``MEMO_NOTE_SUBJECT_RE`` with
    house_unread) so hop CHECKPOINT ``mark_read`` cannot hide unpaid
    successor work (a:38363).
    """
    mark_clause, mark_params = sender_auto_mark_clause(from_agent)
    ts = now()
    with write_connect() as conn:
        candidates = conn.execute(
            f"SELECT id, from_agent, to_agent, subject FROM turns "
            f"WHERE thread = ? AND {mark_clause} "
            f"AND turn_number <= ? AND read_at IS NULL "
            f"AND status != 'superseded'",
            [thread, *mark_params, through_turn],
        ).fetchall()
        to_mark = [
            int(row["id"])
            for row in candidates
            if not is_same_seat_memo_note(
                seat=from_agent,
                from_agent=str(row["from_agent"] or ""),
                to_agent=str(row["to_agent"] or ""),
                subject=row["subject"],
            )
        ]
        if not to_mark:
            return 0
        placeholders = ",".join("?" * len(to_mark))
        cur = conn.execute(
            f"UPDATE turns SET read_at = ? WHERE id IN ({placeholders})",
            [ts, *to_mark],
        )
        marked = max(cur.rowcount, 0)
        if marked:
            skip_pending_wakes_on_pair_mark_read(
                thread_id=thread,
                seat=from_agent,
                turn_ids=to_mark,
                conn=conn,
                now=ts,
            )
    if marked:
        _maybe_close_generate_thread_on_read(thread)
    return marked


def bulk_mark_read_state(
    *,
    thread: str,
    turn_numbers: list[int] | None = None,
    through_turn: int | None = None,
    agent: str | None = None,
) -> int:
    """Bulk mark read — enumerated turn_numbers XOR through_turn+agent."""
    ts = now()
    with write_connect() as conn:
        marked_turn_ids: list[int] = []
        if turn_numbers is not None:
            placeholders = ",".join("?" * len(turn_numbers))
            marked_turn_ids = [
                int(row["id"])
                for row in conn.execute(
                    f"SELECT id FROM turns "
                    f"WHERE thread = ? AND turn_number IN ({placeholders}) "
                    f"AND read_at IS NULL",
                    [thread, *turn_numbers],
                ).fetchall()
            ]
            if marked_turn_ids:
                id_placeholders = ",".join("?" * len(marked_turn_ids))
                cur = conn.execute(
                    f"UPDATE turns SET read_at = ? WHERE id IN ({id_placeholders})",
                    [ts, *marked_turn_ids],
                )
            else:
                cur = conn.execute("SELECT 0")  # no-op; rowcount 0
        else:
            if agent is None or through_turn is None:
                raise ValueError("through_turn requires agent")
            mark_clause, mark_params = sender_auto_mark_clause(agent)
            marked_turn_ids = [
                int(row["id"])
                for row in conn.execute(
                    f"SELECT id FROM turns "
                    f"WHERE thread = ? AND {mark_clause} "
                    f"AND turn_number <= ? AND read_at IS NULL "
                    f"AND status != 'superseded'",
                    [thread, *mark_params, through_turn],
                ).fetchall()
            ]
            if marked_turn_ids:
                id_placeholders = ",".join("?" * len(marked_turn_ids))
                cur = conn.execute(
                    f"UPDATE turns SET read_at = ? WHERE id IN ({id_placeholders})",
                    [ts, *marked_turn_ids],
                )
            else:
                cur = conn.execute("SELECT 0")
        marked = max(cur.rowcount, 0)
        if marked and agent is not None:
            skip_pending_wakes_on_pair_mark_read(
                thread_id=thread,
                seat=agent,
                turn_ids=marked_turn_ids,
                conn=conn,
                now=ts,
            )
    if marked:
        _maybe_close_generate_thread_on_read(thread)
        try:
            from agent_bus_store.operator_observability_hooks import (
                after_lane_mark_read,
            )

            after_lane_mark_read(thread_id=thread, seat_agent=agent)
        except Exception:
            pass
    return marked


def mark_turn_read(turn_id: int, *, seat: str | None = None) -> str | None:
    """Returns read_at timestamp, or None if turn not found."""
    thread_id: str | None = None
    ts: str | None = None
    with write_connect() as conn:
        row = conn.execute(
            "SELECT read_at, thread FROM turns WHERE id = ?", (turn_id,)
        ).fetchone()
        if row is None:
            return None
        if row["read_at"] is not None:
            return row["read_at"]
        thread_id = str(row["thread"])
        ts = now()
        if seat is not None:
            mark_turn_ids_read_for_seat(
                conn,
                seat=seat,
                by_thread={thread_id: [turn_id]},
                ts=ts,
            )
        else:
            conn.execute("UPDATE turns SET read_at = ? WHERE id = ?", (ts, turn_id))

    if thread_id is not None:
        _maybe_close_generate_thread_on_read(thread_id)
        try:
            from agent_bus_store.operator_observability_hooks import (
                after_lane_mark_read,
            )

            after_lane_mark_read(thread_id=thread_id, seat_agent=seat)
        except Exception:
            pass
    return ts


def _maybe_close_generate_thread_on_read(thread_id: str) -> None:
    try:
        from ..close_on_read import maybe_close_generate_thread_on_read

        maybe_close_generate_thread_on_read(thread_id)
    except Exception:
        from universal_logging import get_logger

        get_logger(__name__).warning(
            "close-on-read hook failed: thread=%s",
            thread_id,
            exc_info=True,
        )


def update_turn_status(
    turn_id: int, *, status: str, supersedes_turn: int | None = None
) -> bool:
    """Returns False if turn not found."""
    with write_connect() as conn:
        row = conn.execute("SELECT id FROM turns WHERE id = ?", (turn_id,)).fetchone()
        if row is None:
            return False
        conn.execute(
            "UPDATE turns SET status = ?, supersedes_turn = ? WHERE id = ?",
            (status, supersedes_turn, turn_id),
        )
        return True


def update_turn(
    turn_id: int,
    *,
    subject: str | None = None,
    body: str | None = None,
    append: str | None = None,
) -> dict[str, Any] | None:
    """Update turn subject/body/append. Only permitted while read_at is null.

    ``body`` replaces the entire body; ``append`` concatenates to it.
    Providing both is an error.

    Returns updated turn dict, None if not found.
    Raises TurnAlreadyAcknowledged if read_at is set.
    """
    if body is not None and append is not None:
        raise ValueError("Cannot specify both body (replace) and append")

    with write_connect() as conn:
        row = conn.execute("SELECT * FROM turns WHERE id = ?", (turn_id,)).fetchone()
        if row is None:
            return None
        if row["read_at"] is not None:
            raise TurnAlreadyAcknowledged(
                read_at=row["read_at"],
                thread=row["thread"],
                turn_number=row["turn_number"],
            )

        sets: list[str] = []
        params: list[Any] = []
        if subject is not None:
            sets.append("subject = ?")
            params.append(subject)
        if body is not None:
            sets.append("body = ?")
            params.append(body)
        if append is not None:
            sets.append("body = body || ?")
            params.append(append)
        if not sets:
            return dict(row)

        params.append(turn_id)
        conn.execute(f"UPDATE turns SET {', '.join(sets)} WHERE id = ?", params)
        updated = conn.execute(
            "SELECT * FROM turns WHERE id = ?", (turn_id,)
        ).fetchone()
        return dict(updated)


def get_turn_by_number(thread: str, turn_number: int) -> dict[str, Any] | None:
    """Look up a single turn by thread + turn_number, including attachments."""
    # Pure read — hop-successor get(turn_number) must not take the write FIFO
    # (a:37201 review A1 / bug-class-sweep of get_turns).
    with connect() as conn:
        row = conn.execute(
            "SELECT * FROM turns WHERE thread = ? AND turn_number = ?",
            (thread, turn_number),
        ).fetchone()
        if row is None:
            return None
        d = dict(row)
        att_map = _get_attachments_for_turns(conn, [d["id"]])
        d["attachments"] = att_map.get(d["id"])
        return d


def delete_turn(turn_id: int, *, force: bool = False) -> dict[str, Any]:
    """Delete a single turn by ID.

    If force=False, refuses to delete turns that have been read (read_at set).
    Clears any supersedes_turn references pointing at this turn before deletion.
    Touches updated_at on the parent thread. Does NOT auto-delete an empty thread.

    Returns {"deleted_turn": <turn_id>, "thread": "<id>", "turn_number": <n>}.
    Raises KeyError if turn not found.
    Raises TurnAlreadyAcknowledged if force=False and turn has been read.
    """
    with write_connect() as conn:
        row = conn.execute(
            "SELECT id, thread, turn_number, read_at FROM turns WHERE id = ?",
            (turn_id,),
        ).fetchone()
        if row is None:
            raise KeyError(f"Turn {turn_id} not found")

        if not force and row["read_at"] is not None:
            raise TurnAlreadyAcknowledged(
                read_at=row["read_at"],
                thread=row["thread"],
                turn_number=row["turn_number"],
            )

        thread_id = row["thread"]
        turn_number = row["turn_number"]

        conn.execute(
            "UPDATE turns SET supersedes_turn = NULL WHERE supersedes_turn = ?",
            (turn_id,),
        )
        conn.execute("DELETE FROM turns WHERE id = ?", (turn_id,))
        conn.execute(
            "UPDATE threads SET updated_at = ? WHERE id = ?",
            (now(), thread_id),
        )

    return {
        "deleted_turn": turn_id,
        "thread": thread_id,
        "turn_number": turn_number,
    }


def create_turn(
    *,
    thread_id: str,
    from_agent: str,
    to_agent: str,
    subject: str,
    body: str,
    status: str = "open",
    after_turn: int | None = None,
    supersedes_turn: int | None = None,
    attachments: list[dict[str, Any]] | None = None,
    close: bool = False,
    mark_read: bool = False,
    attested_by: str | None = None,
    user_agent: str | None = None,
    from_agent_id: str | None = None,
    send_idempotency_key: str | None = None,
) -> tuple[dict[str, Any], int, str, int, int, bool]:
    """Post a turn to an existing thread for POST /threads/send continue path.

    Returns ``(thread_row, turn_id, ts, turn_number, marked_read, claimed_existing)``.

    Raises KeyError when thread_id does not exist.
    """
    from .threads import get_thread_with_links, normalize_thread_id
    from .threads_atomic import close_thread

    thread_id = normalize_thread_id(thread_id)
    if get_thread_with_links(thread_id) is None:
        raise KeyError(thread_id)

    effective_after = after_turn if after_turn and after_turn > 0 else None
    turn_id, ts, turn_number, claimed_existing = insert_turn(
        thread=thread_id,
        from_agent=from_agent,
        to_agent=to_agent,
        subject=subject,
        body=body,
        status=status,
        after_turn=effective_after,
        supersedes_turn=supersedes_turn,
        attachments=attachments,
        attested_by=attested_by,
        user_agent=user_agent,
        from_agent_id=from_agent_id,
        send_idempotency_key=send_idempotency_key,
    )

    if claimed_existing:
        thread_row = get_thread_with_links(thread_id)
        if thread_row is None:
            raise KeyError(thread_id)
        return thread_row, turn_id, ts, turn_number, 0, True

    marked_read = 0
    if mark_read:
        through = effective_after if effective_after else turn_number - 1
        marked_read = mark_sender_unread_in_thread(
            thread=thread_id,
            from_agent=from_agent,
            through_turn=through,
        )

    if close:
        close_thread(thread_id, mark_all_read=True)

    thread_row = get_thread_with_links(thread_id)
    if thread_row is None:
        raise KeyError(thread_id)
    return thread_row, turn_id, ts, turn_number, marked_read, False
