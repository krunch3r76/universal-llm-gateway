"""Durable, restart-surviving idempotency + resume ledger for cursor-sdk dispatches.

Replaces the process-local CursorDispatchRegistry. SQLite at
``CURSOR_SDK_DISPATCH_LEDGER`` or ``DATA_DIR`` / ``operator_real_home()/.gateway``
(mirrors event_store.dispatch_journal). The ledger answers "what SHOULD be running";
a process-local task dict answers "what IS running in this process". Never sole authority:
a lost row degrades to Phase-1 loud-failure (thread_dispatch_links + agent-bus reconciler).
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import os
import sqlite3
import threading
import time
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import UTC
from pathlib import Path
from typing import Any

from implement_admission.conductor_g5_nest_pin import pin_g5_nest_dispatch_id
from implement_admission.impresario_envelope import (
    validate_conductor_generation_options,
)
from universal_logging import get_logger
from universal_protocol.errors import ProtocolError

from services.git_integration_worker.cursor_home import operator_real_home
from services.git_integration_worker.cursor_sdk_nest_depth import (
    NestDepthExceeded,
    NestParentNotLive,
    park_stack_depth,
)
from services.git_integration_worker.ledger_pytest_guard import (
    refuse_live_ledger_under_pytest,
)
from services.git_integration_worker.models.cursor_api import (
    CursorDispatchRequest,
    CursorDispatchResponse,
)

CURSOR_SDK_DISPATCH_LEDGER_ENV = "CURSOR_SDK_DISPATCH_LEDGER"

logger = get_logger(__name__)

@dataclass(frozen=True)
class NestChildrenIndex:
    """One watchdog-pass map of parent dispatch id → nested child ids.

    Merges indexed ``nest_under`` column edges with legacy JSON-only rows so
    results match :meth:`CursorDispatchLedger.list_nested_children`.
    """

    by_parent: dict[str, list[str]]
    status_by_id: dict[str, str]


_nest_children_index: ContextVar[tuple[str, NestChildrenIndex] | None] = (
    ContextVar("nest_children_index", default=None)
)

_NEST_INDEX_PREFILTER = (
    "SELECT dispatch_id, nest_under, record_json, status, rowid "
    "FROM cursor_sdk_dispatches "
    "WHERE (COALESCE(nest_under, '') != '' OR record_json LIKE ?) "
    "ORDER BY rowid DESC"
)
_NEST_JSON_LIKE = '%"nest_under"%'


def clear_nested_children_cache() -> None:
    """Test hook — drop pass-scoped nested-child index."""
    _nest_children_index.set(None)


def _conn_db_path(conn: sqlite3.Connection) -> str:
    row = conn.execute("PRAGMA database_list").fetchone()
    if row is None or not row[2]:
        return str(_ledger_path().resolve())
    return str(Path(row[2]).resolve())


def _parent_nest_from_row(row: sqlite3.Row) -> tuple[str, str]:
    """Return ``(dispatch_id, parent_id)`` when this row nests under a parent."""
    dispatch_id = str(row["dispatch_id"])
    parent = str(row["nest_under"] or "").strip()
    if parent:
        return dispatch_id, parent
    try:
        data = json.loads(row["record_json"] or "{}")
    except json.JSONDecodeError:
        return dispatch_id, ""
    if not isinstance(data, dict):
        return dispatch_id, ""
    parent = str(data.get("nest_under") or "").strip()
    return dispatch_id, parent


def _merge_child_id(child_ids: list[str], dispatch_id: str, *, parent: str) -> None:
    if not dispatch_id or dispatch_id == parent or dispatch_id in child_ids:
        return
    child_ids.append(dispatch_id)


def _nested_children_uncached(conn: sqlite3.Connection, *, parent: str) -> list[str]:
    """Column + legacy JSON children; newest ``rowid`` first (no truncation)."""
    child_ids: list[str] = []
    try:
        rows = conn.execute(
            "SELECT dispatch_id FROM cursor_sdk_dispatches WHERE nest_under=? "
            "ORDER BY rowid DESC",
            (parent,),
        ).fetchall()
    except sqlite3.OperationalError:
        rows = []
    for row in rows:
        _merge_child_id(child_ids, str(row["dispatch_id"]), parent=parent)

    try:
        legacy_rows = conn.execute(
            "SELECT dispatch_id, record_json FROM cursor_sdk_dispatches "
            "WHERE record_json LIKE ? "
            "ORDER BY rowid DESC",
            (_NEST_JSON_LIKE,),
        ).fetchall()
    except sqlite3.OperationalError:
        legacy_rows = []
    for row in legacy_rows:
        dispatch_id = str(row["dispatch_id"])
        try:
            data = json.loads(row["record_json"] or "{}")
        except json.JSONDecodeError:
            continue
        if (
            isinstance(data, dict)
            and str(data.get("nest_under") or "").strip() == parent
        ):
            _merge_child_id(child_ids, dispatch_id, parent=parent)
    return child_ids


def build_nest_children_index(conn: sqlite3.Connection) -> NestChildrenIndex:
    """Single prefiltered table read for nest edges (column + legacy JSON)."""
    by_parent: dict[str, list[str]] = {}
    status_by_id: dict[str, str] = {}
    rows = conn.execute(_NEST_INDEX_PREFILTER, (_NEST_JSON_LIKE,)).fetchall()
    for row in rows:
        dispatch_id, parent = _parent_nest_from_row(row)
        status_by_id[dispatch_id] = str(row["status"] or "")
        if not parent or parent == dispatch_id:
            continue
        _merge_child_id(by_parent.setdefault(parent, []), dispatch_id, parent=parent)
    return NestChildrenIndex(by_parent=by_parent, status_by_id=status_by_id)


@contextmanager
def nest_children_watchdog_pass(conn: sqlite3.Connection):
    """Scope one nest index to nested-witness work inside a watchdog tick."""
    db_path = _conn_db_path(conn)
    index = build_nest_children_index(conn)
    token = _nest_children_index.set((db_path, index))
    try:
        yield index
    finally:
        _nest_children_index.reset(token)

_STATUS_QUEUED = "queued"
_STATUS_ADMITTED = "admitted"
_STATUS_RUNNING = "running"
_STATUS_PARKED_WAITING = "parked_waiting"
_STATUS_TERMINAL = ("completed", "failed", "cancelled")
_ACTIVE_WRITER_STATUSES = (_STATUS_ADMITTED, _STATUS_RUNNING)
_STATUS_CHECK = (
    "'queued','admitted','running','parked_waiting','completed','failed','cancelled',"
    "'claimed'"
)
_TERMINAL_STATUS_CHECK = "'completed','failed','cancelled'"
_API_ROLE_ACTIVE_STATUSES = ("queued", "admitted", "running")
_API_ROLE_CLOSEABLE_STATUSES = ",".join(f"'{s}'" for s in _API_ROLE_ACTIVE_STATUSES)
_ACTIVE_IDENTITY_STATUSES = "'queued','admitted','running','parked_waiting'"
_NON_TERMINAL_CONDUCTOR_STATUSES = (
    "'queued','admitted','claimed','running','parked_waiting'"
)
_ACTIVE_WRITE_LEASE_STATUSES = "'admitted','running'"
_CONDUCTOR_HOLDER_SELECT = (
    "SELECT dispatch_id, thread_id, resolved_model, status, started_at, "
    "last_heartbeat_at, record_json, packet_path, source_repo, lease_key, "
    "work_key, source_ref, contract "
    "FROM cursor_sdk_dispatches "
)

_DDL = """
CREATE TABLE IF NOT EXISTS cursor_sdk_dispatches (
    dispatch_id        TEXT PRIMARY KEY,
    fingerprint        TEXT NOT NULL,
    thread_id          TEXT NOT NULL,
    execution_id       TEXT,
    caller_agent       TEXT,
    resolved_model     TEXT NOT NULL,
    packet_path        TEXT,
    message_present    INTEGER NOT NULL DEFAULT 0,
    state_root         TEXT,
    sdk_agent_id       TEXT,
    sdk_run_id         TEXT,
    status             TEXT NOT NULL CHECK (status IN ('queued','admitted','running','parked_waiting','completed','failed','cancelled','claimed')),
    started_at         TEXT,
    last_heartbeat_at  TEXT,
    terminal_status    TEXT CHECK (terminal_status IN ('completed','failed','cancelled')),
    work_fingerprint   TEXT,
    terminal_at        TEXT,
    record_json        TEXT NOT NULL DEFAULT '{}',
    queued_at          TEXT,
    park_child_dispatch_id TEXT
);
CREATE INDEX IF NOT EXISTS idx_sdk_dispatch_running
    ON cursor_sdk_dispatches(status) WHERE status = 'running';
CREATE INDEX IF NOT EXISTS idx_sdk_dispatch_execution
    ON cursor_sdk_dispatches(execution_id);
CREATE TABLE IF NOT EXISTS cursor_dispatch_stop_service (
    stop_id         TEXT PRIMARY KEY,
    serviced_admit  TEXT
);
"""


class DispatchConflict(Exception):  # noqa: N818 — spec name (preserved from registry)
    """Raised when dispatch_id fingerprint does not match a prior admission."""


class LedgerUnreadable(Exception):  # noqa: N818 — plan name (a:39715)
    """A read-only ledger open could not return live write holders."""


class WriteLeaseHeld(Exception):  # noqa: N818 — release-before-admit fence (25956)
    """Raised when ``refuse_if_lease_held`` blocks a would-be queued write admit.

    Evaluated inside the same ``BEGIN IMMEDIATE`` transaction as the conflict
    SELECT — preflight alone is racy (TOCTOU). R1 soundness depends on orphan
    reclaim via ``cursor_sdk_park.orphan_holders`` / ``queue_stall_lease_keys``.
    """

    def __init__(
        self,
        *,
        lease_key: str,
        holder_dispatch_id: str | None,
        holder_thread_id: str | None,
        queue_depth: int = 0,
    ) -> None:
        self.lease_key = lease_key
        self.holder_dispatch_id = holder_dispatch_id
        self.holder_thread_id = holder_thread_id
        self.queue_depth = queue_depth
        super().__init__(
            f"write lease {lease_key!r} held by {holder_dispatch_id!r} "
            f"(queue_depth={queue_depth})"
        )


class ResumeBehindCaller(Exception):  # noqa: N818 — not a retryable lease wait
    """resume_of whose caller is the live write-lease holder.

    Raised inside the admit transaction before INSERT. The child would stay
    queued until the caller exits, and the caller's poll waits on that child.
    Not WriteLeaseHeld: the route maps that exception to a retryable 409, and
    retrying this same resume_of cannot free the lease the caller still holds.
    """

    def __init__(
        self,
        *,
        lease_key: str,
        holder_dispatch_id: str,
        holder_thread_id: str | None,
    ) -> None:
        self.lease_key = lease_key
        self.holder_dispatch_id = holder_dispatch_id
        self.holder_thread_id = holder_thread_id
        self.fix_hint = (
            f"caller {holder_dispatch_id} holds this write lease, so resume_of "
            "would queue behind its own caller. Exit this dispatch, then "
            "resume_of the terminal parent (exit-then-resume_of inherits the "
            "agent store via emit_sdk_worker_resumed). Or re-admit with "
            f"nest_under={holder_dispatch_id} and omit resume_of (nest_under "
            "parks the holder and does not inherit the agent store). Do not "
            "send nest_under and resume_of together."
        )
        super().__init__(
            f"resume_of caller {holder_dispatch_id!r} holds write lease {lease_key!r}"
        )


class WorkerThreadOccupied(Exception):  # noqa: N818 — second live admit on thread
    """Raised when a top-level admit would occupy a thread that already has a live runner."""

    def __init__(
        self,
        *,
        holder_dispatch_id: str,
        holder_thread_id: str,
        incoming_dispatch_id: str,
    ) -> None:
        self.holder_dispatch_id = holder_dispatch_id
        self.holder_thread_id = holder_thread_id
        self.incoming_dispatch_id = incoming_dispatch_id
        super().__init__(
            f"worker thread {holder_thread_id!r} already holds live dispatch "
            f"{holder_dispatch_id!r}; refuse second top-level generate "
            f"{incoming_dispatch_id!r}"
        )


class SourceRefConflict(Exception):  # noqa: N818 — peer work-identity gate
    """Raised when a non-terminal dispatch already holds the same work identity.

    Attributes:
        source_ref: Work-item identity that collided (legacy / fallback).
        work_key: Stable work identity when supplied by caller.
        work_fingerprint: Content-identity fingerprint when the dup gate fires.
        holder_dispatch_id: In-flight peer dispatch id.
        holder_thread_id: In-flight peer bus thread id, when persisted.
        holder_kind: ``conductor`` | ``implement`` | ``claim`` | ``other`` for steer hints.
        steer: Caller may pass ``nest_under`` / ``resume_of`` / ``reuse_thread``.
    """

    def __init__(
        self,
        *,
        source_ref: str | None,
        holder_dispatch_id: str,
        holder_thread_id: str | None,
        work_key: str | None = None,
        work_fingerprint: str | None = None,
        holder_kind: str | None = None,
        steer: dict[str, str] | None = None,
        holder_surface: str | None = None,
        lease_epoch: int | None = None,
    ) -> None:
        self.source_ref = source_ref
        self.work_key = work_key
        self.work_fingerprint = work_fingerprint
        self.holder_dispatch_id = holder_dispatch_id
        self.holder_thread_id = holder_thread_id
        self.holder_kind = holder_kind
        self.steer = steer
        self.holder_surface = holder_surface
        self.lease_epoch = lease_epoch
        identity = work_key or work_fingerprint or source_ref or "?"
        super().__init__(
            f"work identity {identity!r} already has non-terminal dispatch "
            f"(holder_dispatch_id={holder_dispatch_id!r}, "
            f"holder_thread_id={holder_thread_id!r})"
        )


class RemintCapExceeded(Exception):  # noqa: N818 — Gate 4 soft cap
    """Raised when ``work_key_seq`` exceeds cap without ``force``."""

    def __init__(
        self,
        *,
        work_key: str,
        work_key_seq: int,
        cap: int,
    ) -> None:
        self.work_key = work_key
        self.work_key_seq = work_key_seq
        self.cap = cap
        super().__init__(
            f"work_key {work_key!r} remint seq {work_key_seq} exceeds cap {cap}"
        )


class DispatchNotFound(Exception):  # noqa: N818 — operator cancel lookup
    """Raised when ``dispatch_id`` is absent from the durable ledger."""

    def __init__(self, dispatch_id: str) -> None:
        self.dispatch_id = dispatch_id
        super().__init__(f"dispatch_id {dispatch_id!r} not found")


class NotCancellableRunning(Exception):  # noqa: N818 — MVP running/parked veto
    """Typed refusal when operator cancel cannot stop a live worker row."""

    def __init__(
        self,
        *,
        dispatch_id: str,
        status: str,
        thread_id: str | None,
    ) -> None:
        self.dispatch_id = dispatch_id
        self.status = status
        self.thread_id = thread_id
        super().__init__(
            f"dispatch_id {dispatch_id!r} status={status!r} is not cancellable"
        )


def _now() -> str:
    from datetime import datetime

    return datetime.now(UTC).isoformat()


def resolve_cursor_sdk_dispatch_ledger_path() -> Path:
    """Production dispatch ledger path — immune to per-dispatch ``HOME`` overlays.

    Resolution order (first hit wins):

    1. ``CURSOR_SDK_DISPATCH_LEDGER`` — GIW exports this into cursor-sdk bridge argv.
    2. ``$DATA_DIR/cursor-sdk-dispatch.db`` when ``DATA_DIR`` is set.
    3. ``operator_real_home()/.gateway/cursor-sdk-dispatch.db`` (never ``Path.home()``,
       which follows a per-dispatch HOME overlay into a shadow DB).
    """
    pinned = os.environ.get(CURSOR_SDK_DISPATCH_LEDGER_ENV, "").strip()
    if pinned:
        db_path = Path(pinned).expanduser()
        refuse_live_ledger_under_pytest(db_path.parent, ledger_label="dispatch ledger")
        db_path.parent.mkdir(parents=True, exist_ok=True)
        return db_path.resolve()
    data_dir = Path(
        os.getenv("DATA_DIR", str(operator_real_home() / ".gateway"))
    ).expanduser()
    refuse_live_ledger_under_pytest(data_dir, ledger_label="dispatch ledger")
    data_dir.mkdir(parents=True, exist_ok=True)
    return (data_dir / "cursor-sdk-dispatch.db").resolve()


def dispatch_ledger_env_vars() -> dict[str, str]:
    """Env pin GIW injects into cursor-sdk bridge argv (``build_bridge_command``)."""
    return {
        CURSOR_SDK_DISPATCH_LEDGER_ENV: str(resolve_cursor_sdk_dispatch_ledger_path())
    }


def _ledger_path() -> Path:
    return resolve_cursor_sdk_dispatch_ledger_path()


def _open_ledger_connection(path: Path | None = None) -> sqlite3.Connection:
    """Open ledger DB; retry WAL pragma under concurrent first-open races.

    Caller must ``close()`` the connection. Prefer ``with _connect() as conn`` so
    commit/rollback/close run deterministically.
    """
    db_path = path or _ledger_path()
    last_err: sqlite3.OperationalError | None = None
    for attempt in range(40):
        conn = sqlite3.connect(db_path, timeout=30.0)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA foreign_keys=ON")
            return conn
        except sqlite3.OperationalError as exc:
            conn.close()
            msg = str(exc).lower()
            if "locked" not in msg and "busy" not in msg:
                raise
            last_err = exc
            time.sleep(0.02 * (attempt + 1))
    assert last_err is not None
    raise last_err


@contextlib.contextmanager
def _connect(path: Path | None = None):
    """Commit on success, roll back on error, always close."""
    conn = _open_ledger_connection(path)
    try:
        yield conn
        conn.commit()
    except BaseException:
        conn.rollback()
        raise
    finally:
        conn.close()


_STEER_DELIVERY_ACTIVE_STATUSES = (
    _STATUS_QUEUED,
    _STATUS_ADMITTED,
    _STATUS_RUNNING,
    _STATUS_PARKED_WAITING,
)


def _read_only_ledger_connect() -> sqlite3.Connection | None:
    """Open the dispatch ledger read-only; None when the file does not exist yet."""
    path = _ledger_path()
    if not path.is_file():
        return None
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=5.0)
    conn.row_factory = sqlite3.Row
    return conn


def read_active_resume_steer_dispatch(*, thread_id: str) -> dict[str, Any] | None:
    """Newest non-terminal cursor-sdk row on ``thread_id`` with ``resume_of`` set."""
    house = str(thread_id or "").strip()
    if not house:
        return None
    conn = _read_only_ledger_connect()
    if conn is None:
        return None
    try:
        placeholders = ",".join("?" * len(_STEER_DELIVERY_ACTIVE_STATUSES))
        row = conn.execute(
            f"""
            SELECT dispatch_id, execution_id, resume_of, status
            FROM cursor_sdk_dispatches
            WHERE thread_id = ?
              AND resume_of IS NOT NULL
              AND trim(resume_of) != ''
              AND status IN ({placeholders})
            ORDER BY COALESCE(started_at, queued_at) DESC, rowid DESC
            LIMIT 1
            """,
            (house, *_STEER_DELIVERY_ACTIVE_STATUSES),
        ).fetchone()
    finally:
        conn.close()
    if row is None:
        return None
    return {
        "dispatch_id": row["dispatch_id"],
        "execution_id": row["execution_id"],
        "resume_of": row["resume_of"],
        "status": row["status"],
    }


def read_latest_dispatch_for_thread(*, thread_id: str) -> dict[str, Any] | None:
    """Latest ledger row for ``thread_id`` by insert order (any status)."""
    house = str(thread_id or "").strip()
    if not house:
        return None
    conn = _read_only_ledger_connect()
    if conn is None:
        return None
    try:
        row = conn.execute(
            """
            SELECT dispatch_id, execution_id, resume_of, status
            FROM cursor_sdk_dispatches
            WHERE thread_id = ?
            ORDER BY rowid DESC
            LIMIT 1
            """,
            (house,),
        ).fetchone()
    finally:
        conn.close()
    if row is None:
        return None
    return {
        "dispatch_id": row["dispatch_id"],
        "execution_id": row["execution_id"],
        "resume_of": row["resume_of"],
        "status": row["status"],
    }


@dataclass(frozen=True, slots=True)
class LedgerRow:
    dispatch_id: str
    thread_id: str
    execution_id: str | None
    caller_agent: str | None
    resolved_model: str
    state_root: str | None
    sdk_agent_id: str | None
    sdk_run_id: str | None
    status: str
    started_at: str | None
    last_heartbeat_at: str | None
    source_repo: str | None = None
    contract: str | None = None
    read_only: bool = False
    record_json: str = "{}"
    resume_of: str | None = None
    terminal_status: str | None = None


@dataclass(frozen=True, slots=True)
class PromotedDispatch:
    """FIFO head promoted from queued → admitted."""

    dispatch_id: str
    thread_id: str
    execution_id: str | None
    caller_agent: str | None
    resolved_model: str
    source_repo: str | None
    contract: str | None
    read_only: bool
    record_json: str
    lease_key: str | None = None


@dataclass(frozen=True, slots=True)
class TerminalMarkResult:
    """Outcome of :meth:`CursorDispatchLedger.mark_terminal_checked`.

    ``marked`` is ``False`` only on the guarded path, when another writer closed
    the row first. ``lease_key`` is then ``None`` because nothing was released.
    """

    marked: bool
    lease_key: str | None = None


@dataclass(frozen=True, slots=True)
class CancelDispatchResult:
    """Outcome of operator cancel — ledger authority; route emits events."""

    outcome: str
    row: dict[str, Any]
    lease_key: str | None = None
    needs_promote: bool = False


def _dispatch_record_json(req: CursorDispatchRequest) -> str:
    payload = {
        "model": req.model,
        "message": req.message,
        "packet_path": req.packet_path,
        "handoff_contract": req.handoff_contract,
        "prompt_preamble": req.prompt_preamble,
        "skills": req.skills,
        "model_knobs": req.model_knobs,
        "read_only": req.read_only,
        "lane": req.lane,
        "worktree_isolated": req.worktree_isolated,
        "worktree_path": req.worktree_path,
        "admitted_via": req.admitted_via,
        "nest_under": req.nest_under,
        "workspace": req.workspace,
        "wake_lane": req.wake_lane,
        "parent_dispatch_thread_id": req.parent_dispatch_thread_id,
    }
    if req.request_id is not None:
        payload["request_id"] = req.request_id
    if req.generation_options is not None:
        payload["generation_options"] = req.generation_options
    if req.ban_override:
        payload["ban_override"] = True
    if req.ban_override_reason:
        payload["ban_override_reason"] = req.ban_override_reason
    if req.model_ban_override_event_id:
        payload["model_ban_override_event_id"] = req.model_ban_override_event_id
    if req.ban_override and req.model_ban_override_event_id:
        payload["model_ban_waiver"] = {
            "event_id": str(req.model_ban_override_event_id).strip(),
            "reason": str(req.ban_override_reason or "").strip(),
            "caller": str(req.caller_agent or "").strip() or None,
        }
    return json.dumps(payload, sort_keys=True, separators=(",", ":"))


def _lease_epoch_max(conn: sqlite3.Connection, *, work_key: str) -> int:
    row = conn.execute(
        "SELECT MAX(COALESCE(lease_epoch, 0)) AS m FROM cursor_sdk_dispatches "
        "WHERE work_key=?",
        (work_key,),
    ).fetchone()
    return int(row["m"] or 0) if row is not None else 0


def bump_lease_epoch_conn(conn: sqlite3.Connection, *, work_key: str) -> int:
    """Monotonic per-``work_key`` epoch bump inside an open transaction."""
    return _lease_epoch_max(conn, work_key=work_key) + 1


def _holder_surface_from_record(record_json: str | None) -> str | None:
    try:
        data = json.loads(record_json or "{}")
    except json.JSONDecodeError:
        return None
    if not isinstance(data, dict):
        return None
    gen = data.get("generation_options")
    if isinstance(gen, dict):
        imp = gen.get("impresario")
        if isinstance(imp, dict):
            surface = imp.get("surface")
            if isinstance(surface, str) and surface.strip():
                return surface.strip()
    return None


def _lease_epoch_from_row(row: sqlite3.Row | Any) -> int | None:
    if row is None:
        return None
    keys = row.keys() if hasattr(row, "keys") else ()
    if "lease_epoch" not in keys:
        return None
    val = row["lease_epoch"]
    if val is None:
        return None
    try:
        return int(val)
    except (TypeError, ValueError):
        return None


def _emit_impresario_admit_refused(
    *,
    work_key: str | None,
    code: str,
    message: str,
    dispatch_id: str | None,
) -> None:
    from implement_admission.impresario_events import ImpresarioAdmitRefused

    from services.git_integration_worker.cursor_sdk_events import emit_frontier_event

    emit_frontier_event(
        ImpresarioAdmitRefused(
            work_key=work_key,
            code=code,
            message=message,
            dispatch_id=dispatch_id,
        )
    )


def _emit_impresario_lease_acquired(
    *,
    work_key: str,
    lease_epoch: int,
    dispatch_id: str,
    surface: str | None = None,
) -> None:
    from implement_admission.impresario_events import ImpresarioLeaseAcquired

    from services.git_integration_worker.cursor_sdk_events import emit_frontier_event

    emit_frontier_event(
        ImpresarioLeaseAcquired(
            work_key=work_key,
            lease_epoch=lease_epoch,
            dispatch_id=dispatch_id,
            surface=surface,
        )
    )


def resolve_conductor_summoning_thread_id(
    *,
    packet_summoning_thread_id: str | None,
    explicit_summoning_thread_id: str | None = None,
    worker_thread_id: str | None = None,
) -> str | None:
    """Resolve conductor ``summoning_thread_id`` — never substitute worker thread id."""
    _ = worker_thread_id
    explicit = str(explicit_summoning_thread_id or "").strip()
    if explicit:
        return explicit
    packet = str(packet_summoning_thread_id or "").strip()
    if packet:
        return packet
    return None


def _subject_preview(record_json: str, packet_path: str | None = None) -> str | None:
    try:
        data = json.loads(record_json) if record_json else {}
    except json.JSONDecodeError:
        data = {}
    if not isinstance(data, dict):
        data = {}
    message = data.get("message")
    if isinstance(message, str) and message.strip():
        first_line = message.strip().splitlines()[0].strip()
        if first_line:
            return first_line[:120]
    path = data.get("packet_path") or packet_path
    if isinstance(path, str) and path.strip():
        return Path(path.strip()).name[:120]
    return None


def _row_identity_fields(row: sqlite3.Row | None) -> dict[str, Any]:
    if row is None:
        return {"work_key": None, "source_ref": None, "contract": None}
    keys = row.keys() if hasattr(row, "keys") else ()
    record_json = row["record_json"] if "record_json" in keys else "{}"
    work_key = row["work_key"] if "work_key" in keys else None
    source_ref = row["source_ref"] if "source_ref" in keys else None
    contract = row["contract"] if "contract" in keys else None
    try:
        data = json.loads(record_json) if record_json else {}
    except json.JSONDecodeError:
        data = {}
    if isinstance(data, dict):
        if not work_key:
            wk = data.get("work_key")
            if isinstance(wk, str) and wk.strip():
                work_key = wk.strip()
        if not source_ref:
            sr = data.get("source_ref")
            if isinstance(sr, str) and sr.strip():
                source_ref = sr.strip()
        if not contract:
            raw_contract = data.get("contract") or data.get("handoff_contract")
            if isinstance(raw_contract, str) and raw_contract.strip():
                contract = raw_contract.strip()
    return {
        "work_key": work_key,
        "source_ref": source_ref,
        "contract": contract,
    }


def _holder_projection(row: sqlite3.Row | None) -> dict[str, Any]:
    if row is None:
        return {
            "holder_dispatch_id": None,
            "holder_thread_id": None,
            "holder_resolved_model": None,
            "holder_subject_preview": None,
            "holder_status": None,
            "holder_started_at": None,
            "holder_last_heartbeat_at": None,
            "work_key": None,
            "source_ref": None,
            "contract": None,
            "holder_work_key": None,
            "holder_source_ref": None,
            "holder_contract": None,
        }
    record_json = row["record_json"] if "record_json" in row.keys() else "{}"
    packet_path = row["packet_path"] if "packet_path" in row.keys() else None
    identity = _row_identity_fields(row)
    return {
        "holder_dispatch_id": row["dispatch_id"],
        "holder_thread_id": row["thread_id"],
        "holder_resolved_model": row["resolved_model"],
        "holder_subject_preview": _subject_preview(record_json or "{}", packet_path),
        "holder_status": row["status"],
        "holder_started_at": row["started_at"] if "started_at" in row.keys() else None,
        "holder_last_heartbeat_at": (
            row["last_heartbeat_at"] if "last_heartbeat_at" in row.keys() else None
        ),
        **identity,
        "holder_work_key": identity["work_key"],
        "holder_source_ref": identity["source_ref"],
        "holder_contract": identity["contract"],
    }


def _resolve_lease_key(
    *, lease_key: str | None = None, source_repo: str | None = None
) -> str | None:
    """Normalize lease lookup key — ``lease_key`` wins; Lane-A falls back to ``source_repo``."""
    return lease_key if lease_key is not None else source_repo


def _fetch_write_lease_holder_conn(
    conn: sqlite3.Connection,
    *,
    lease_key: str | None = None,
    source_repo: str | None = None,
) -> sqlite3.Row | None:
    key = _resolve_lease_key(lease_key=lease_key, source_repo=source_repo)
    if key:
        return conn.execute(
            f"{_CONDUCTOR_HOLDER_SELECT}"
            "WHERE lease_key=? AND COALESCE(read_only,0)=0 "
            f"AND status IN ({_ACTIVE_WRITE_LEASE_STATUSES}) "
            "ORDER BY rowid ASC LIMIT 1",
            (key,),
        ).fetchone()
    return conn.execute(
        f"{_CONDUCTOR_HOLDER_SELECT}"
        "WHERE rowid IN ("
        "  SELECT rowid FROM cursor_sdk_dispatches "
        f"  WHERE COALESCE(read_only,0)=0 AND status IN ({_ACTIVE_WRITE_LEASE_STATUSES})"
        ") ORDER BY rowid ASC LIMIT 1"
    ).fetchone()


def _fetch_write_lease_holders_conn(
    conn: sqlite3.Connection, *, lease_key: str | None = None
) -> list[dict[str, Any]]:
    """Live write-capable holders (``admitted`` / ``running``) for lease accounting."""
    if lease_key:
        rows = conn.execute(
            f"{_CONDUCTOR_HOLDER_SELECT}"
            "WHERE lease_key=? AND COALESCE(read_only,0)=0 "
            f"AND status IN ({_ACTIVE_WRITE_LEASE_STATUSES}) ORDER BY rowid ASC",
            (lease_key,),
        ).fetchall()
    else:
        rows = conn.execute(
            f"{_CONDUCTOR_HOLDER_SELECT}"
            "WHERE rowid IN ("
            "  SELECT rowid FROM cursor_sdk_dispatches "
            f"  WHERE COALESCE(read_only,0)=0 AND status IN ({_ACTIVE_WRITE_LEASE_STATUSES})"
            ") ORDER BY rowid ASC"
        ).fetchall()
    return [_holder_projection(row) for row in rows]


def read_live_write_holders(path: Path | str) -> list[dict[str, Any]]:
    """Unkeyed live write holders from a read-only URI open.

    Opens ``file:{path}?mode=ro`` with ``uri=True``. No lease key, no mkdir,
    and no DDL. A missing file, a missing table, or any sqlite error raises
    ``LedgerUnreadable``. Not used on the reexec path unless a caller injects
    a reader.
    """
    uri = f"file:{Path(path).as_posix()}?mode=ro"
    try:
        conn = sqlite3.connect(uri, uri=True, timeout=30.0)
    except sqlite3.Error as exc:
        raise LedgerUnreadable(str(exc)) from exc
    try:
        conn.row_factory = sqlite3.Row
        try:
            return _fetch_write_lease_holders_conn(conn)
        except sqlite3.Error as exc:
            raise LedgerUnreadable(str(exc)) from exc
    finally:
        conn.close()


def _count_non_terminal_conductors_conn(conn: sqlite3.Connection) -> int:
    row = conn.execute(
        "SELECT COUNT(*) AS n FROM cursor_sdk_dispatches "
        f"WHERE contract='conductor' AND status IN ({_NON_TERMINAL_CONDUCTOR_STATUSES})"
    ).fetchone()
    return int(row["n"]) if row is not None else 0


def _fetch_active_holder_conn(
    conn: sqlite3.Connection,
    *,
    lease_key: str | None = None,
    source_repo: str | None = None,
) -> sqlite3.Row | None:
    """First store non-terminal conductor row (``/active-work`` / roster truth)."""
    del lease_key, source_repo
    return conn.execute(
        f"{_CONDUCTOR_HOLDER_SELECT}"
        "WHERE contract='conductor' "
        f"AND status IN ({_NON_TERMINAL_CONDUCTOR_STATUSES}) "
        "ORDER BY rowid ASC LIMIT 1"
    ).fetchone()


def _fetch_active_holders_conn(
    conn: sqlite3.Connection, *, lease_key: str | None = None
) -> list[dict[str, Any]]:
    """Every store non-terminal conductor for active-work / roster promotion."""
    del lease_key
    rows = conn.execute(
        f"{_CONDUCTOR_HOLDER_SELECT}"
        "WHERE contract='conductor' "
        f"AND status IN ({_NON_TERMINAL_CONDUCTOR_STATUSES}) "
        "ORDER BY rowid ASC"
    ).fetchall()
    return [_holder_projection(row) for row in rows]


def _response_from_row(
    row: sqlite3.Row,
    *,
    admission: CursorDispatchResponse,
    queue_position: int | None = None,
    holder: dict[str, Any] | None = None,
) -> CursorDispatchResponse:
    status = row["status"]
    if status == _STATUS_QUEUED:
        holder_fields = holder or _holder_projection(None)
        return CursorDispatchResponse(
            admitted=False,
            dispatch_id=row["dispatch_id"],
            thread_id=row["thread_id"],
            model_id=row["resolved_model"],
            status="queued",
            queue_position=queue_position,
            since=row["queued_at"],
            **holder_fields,
        )
    if status in _STATUS_TERMINAL:
        return CursorDispatchResponse(
            admitted=True,
            dispatch_id=row["dispatch_id"],
            thread_id=row["thread_id"],
            model_id=row["resolved_model"],
            status=status,  # type: ignore[arg-type]
        )
    return CursorDispatchResponse(
        admitted=True,
        dispatch_id=row["dispatch_id"],
        thread_id=row["thread_id"],
        model_id=row["resolved_model"],
        status="admitted",
    )


def _migrate_queued_status(conn: sqlite3.Connection) -> None:
    """Extend the status CHECK to include ``queued`` on pre-v4 databases."""
    row = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type='table' AND name='cursor_sdk_dispatches'"
    ).fetchone()
    if row is None or row["sql"] is None or "'queued'" in row["sql"]:
        return
    conn.executescript(
        """
        CREATE TABLE cursor_sdk_dispatches_v4 (
            dispatch_id        TEXT PRIMARY KEY,
            fingerprint        TEXT NOT NULL,
            thread_id          TEXT NOT NULL,
            execution_id       TEXT,
            caller_agent       TEXT,
            resolved_model     TEXT NOT NULL,
            packet_path        TEXT,
            message_present    INTEGER NOT NULL DEFAULT 0,
            state_root         TEXT,
            sdk_agent_id       TEXT,
            sdk_run_id         TEXT,
            status             TEXT NOT NULL CHECK (status IN ('queued','admitted','running','completed','failed')),
            started_at         TEXT,
            last_heartbeat_at  TEXT,
            terminal_status    TEXT CHECK (terminal_status IN ('completed','failed')),
            terminal_at        TEXT,
            record_json        TEXT NOT NULL DEFAULT '{}',
            wt_baseline        TEXT,
            contract           TEXT,
            source_repo        TEXT,
            read_only          INTEGER NOT NULL DEFAULT 0,
            worker_instance    TEXT,
            queued_at          TEXT
        );
        INSERT INTO cursor_sdk_dispatches_v4 (
            dispatch_id, fingerprint, thread_id, execution_id, caller_agent,
            resolved_model, packet_path, message_present, state_root,
            sdk_agent_id, sdk_run_id, status, started_at, last_heartbeat_at,
            terminal_status, terminal_at, record_json, wt_baseline, contract,
            source_repo, read_only, worker_instance, queued_at
        )
        SELECT
            dispatch_id, fingerprint, thread_id, execution_id, caller_agent,
            resolved_model, packet_path, message_present, state_root,
            sdk_agent_id, sdk_run_id, status, started_at, last_heartbeat_at,
            terminal_status, terminal_at, record_json, wt_baseline, contract,
            source_repo, read_only, worker_instance, NULL
        FROM cursor_sdk_dispatches;
        DROP TABLE cursor_sdk_dispatches;
        ALTER TABLE cursor_sdk_dispatches_v4 RENAME TO cursor_sdk_dispatches;
        CREATE INDEX IF NOT EXISTS idx_sdk_dispatch_running
            ON cursor_sdk_dispatches(status) WHERE status = 'running';
        CREATE INDEX IF NOT EXISTS idx_sdk_dispatch_execution
            ON cursor_sdk_dispatches(execution_id);
        """
    )


def _migrate_parked_waiting_status(conn: sqlite3.Connection) -> None:
    """Extend status CHECK with ``parked_waiting`` + park_child column."""
    row = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type='table' AND name='cursor_sdk_dispatches'"
    ).fetchone()
    if row is None or row["sql"] is None:
        return
    needs_status = "'parked_waiting'" not in row["sql"]
    cols = {r["name"] for r in conn.execute("PRAGMA table_info(cursor_sdk_dispatches)")}
    needs_col = "park_child_dispatch_id" not in cols
    if not needs_status and not needs_col:
        return
    if needs_col and not needs_status:
        _add_column_if_missing(conn, cols, "park_child_dispatch_id", "TEXT")
        return
    has_source_ref = "source_ref" in cols
    source_ref_select = "source_ref" if has_source_ref else "NULL"
    conn.executescript(
        f"""
        CREATE TABLE cursor_sdk_dispatches_v5 (
            dispatch_id        TEXT PRIMARY KEY,
            fingerprint        TEXT NOT NULL,
            thread_id          TEXT NOT NULL,
            execution_id       TEXT,
            caller_agent       TEXT,
            resolved_model     TEXT NOT NULL,
            packet_path        TEXT,
            message_present    INTEGER NOT NULL DEFAULT 0,
            state_root         TEXT,
            sdk_agent_id       TEXT,
            sdk_run_id         TEXT,
            status             TEXT NOT NULL CHECK (
                status IN ({_STATUS_CHECK})
            ),
            started_at         TEXT,
            last_heartbeat_at  TEXT,
            terminal_status    TEXT CHECK (terminal_status IN ('completed','failed')),
            terminal_at        TEXT,
            record_json        TEXT NOT NULL DEFAULT '{{}}',
            wt_baseline        TEXT,
            contract           TEXT,
            source_repo        TEXT,
            read_only          INTEGER NOT NULL DEFAULT 0,
            worker_instance    TEXT,
            queued_at          TEXT,
            source_ref         TEXT,
            park_child_dispatch_id TEXT
        );
        INSERT INTO cursor_sdk_dispatches_v5 (
            dispatch_id, fingerprint, thread_id, execution_id, caller_agent,
            resolved_model, packet_path, message_present, state_root,
            sdk_agent_id, sdk_run_id, status, started_at, last_heartbeat_at,
            terminal_status, terminal_at, record_json, wt_baseline, contract,
            source_repo, read_only, worker_instance, queued_at, source_ref,
            park_child_dispatch_id
        )
        SELECT
            dispatch_id, fingerprint, thread_id, execution_id, caller_agent,
            resolved_model, packet_path, message_present, state_root,
            sdk_agent_id, sdk_run_id, status, started_at, last_heartbeat_at,
            terminal_status, terminal_at, record_json, wt_baseline, contract,
            source_repo, read_only, worker_instance, queued_at,
            {source_ref_select},
            NULL
        FROM cursor_sdk_dispatches;
        DROP TABLE cursor_sdk_dispatches;
        ALTER TABLE cursor_sdk_dispatches_v5 RENAME TO cursor_sdk_dispatches;
        CREATE INDEX IF NOT EXISTS idx_sdk_dispatch_running
            ON cursor_sdk_dispatches(status) WHERE status = 'running';
        CREATE INDEX IF NOT EXISTS idx_sdk_dispatch_execution
            ON cursor_sdk_dispatches(execution_id);
        CREATE INDEX IF NOT EXISTS idx_sdk_dispatch_parked
            ON cursor_sdk_dispatches(source_repo, status)
            WHERE status = 'parked_waiting';
        """
    )


def _migrate_lease_key_column(conn: sqlite3.Connection) -> None:
    """Add explicit ``lease_key`` column; backfill from ``source_repo``."""
    cols = {r["name"] for r in conn.execute("PRAGMA table_info(cursor_sdk_dispatches)")}
    _add_column_if_missing(conn, cols, "lease_key", "TEXT")
    conn.execute(
        "UPDATE cursor_sdk_dispatches SET lease_key=source_repo "
        "WHERE source_repo IS NOT NULL AND lease_key IS NULL"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_sdk_dispatch_queued_lease "
        "ON cursor_sdk_dispatches(lease_key, worker_instance, status) "
        "WHERE status = 'queued'"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_sdk_dispatch_parked_lease "
        "ON cursor_sdk_dispatches(lease_key, status) "
        "WHERE status = 'parked_waiting'"
    )


def _work_fingerprint_from_parts(
    *,
    thread_id: str | None,
    packet_path: str | None,
    message: str | None,
    read_only: bool,
) -> str | None:
    if not thread_id:
        return None
    message_hash: str | None = None
    if message:
        message_hash = hashlib.sha256(message.encode()).hexdigest()
    if not packet_path and not message_hash:
        return None
    payload = {
        "thread_id": thread_id,
        "packet_path": packet_path,
        "message_hash": message_hash,
        "read_only": read_only,
    }
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode()).hexdigest()


def _work_fingerprint_from_record_json(
    *,
    thread_id: str | None,
    packet_path: str | None,
    record_json: str,
    read_only: bool,
) -> str | None:
    message: str | None = None
    try:
        data = json.loads(record_json or "{}")
    except json.JSONDecodeError:
        data = {}
    if isinstance(data, dict):
        raw = data.get("message")
        if isinstance(raw, str) and raw:
            message = raw
        path = data.get("packet_path")
        if isinstance(path, str) and path:
            packet_path = path
        if "read_only" in data:
            read_only = bool(data["read_only"])
    return _work_fingerprint_from_parts(
        thread_id=thread_id,
        packet_path=packet_path,
        message=message,
        read_only=read_only,
    )


def _row_to_dict(row: sqlite3.Row) -> dict[str, Any]:
    return {k: row[k] for k in row.keys()}


def _merge_record_json_conn(
    conn: sqlite3.Connection,
    *,
    dispatch_id: str,
    patch: dict[str, Any],
) -> None:
    """Read ``record_json``, shallow-merge ``patch``, and write it back on ``conn``.

    The caller must hold ``BEGIN IMMEDIATE`` on ``conn``; this opens no transaction.
    """
    row = conn.execute(
        "SELECT record_json FROM cursor_sdk_dispatches WHERE dispatch_id=?",
        (dispatch_id,),
    ).fetchone()
    if row is None:
        return
    try:
        data = json.loads(row["record_json"] or "{}")
    except json.JSONDecodeError:
        data = {}
    if not isinstance(data, dict):
        data = {}
    data.update(patch)
    conn.execute(
        "UPDATE cursor_sdk_dispatches SET record_json=? WHERE dispatch_id=?",
        (json.dumps(data, sort_keys=True, separators=(",", ":")), dispatch_id),
    )


def _merge_record_json_subobject_conn(
    conn: sqlite3.Connection,
    *,
    dispatch_id: str,
    subkey: str,
    patch: dict[str, Any],
) -> None:
    """Read ``record_json``, merge ``patch`` into its ``subkey`` dict, write it back.

    The caller must hold ``BEGIN IMMEDIATE`` on ``conn``; this opens no transaction.
    """
    row = conn.execute(
        "SELECT record_json FROM cursor_sdk_dispatches WHERE dispatch_id=?",
        (dispatch_id,),
    ).fetchone()
    if row is None:
        return
    try:
        data = json.loads(row["record_json"] or "{}")
    except json.JSONDecodeError:
        data = {}
    if not isinstance(data, dict):
        data = {}
    sub = data.get(subkey)
    if not isinstance(sub, dict):
        sub = {}
    for key, value in patch.items():
        if value is None:
            sub.pop(key, None)
        else:
            sub[key] = value
    data[subkey] = sub
    conn.execute(
        "UPDATE cursor_sdk_dispatches SET record_json=? WHERE dispatch_id=?",
        (json.dumps(data, sort_keys=True, separators=(",", ":")), dispatch_id),
    )


_HOP_LINEAGE_WALK_MAX = 32


def _ledger_row_hop_from(conn: sqlite3.Connection, dispatch_id: str) -> str | None:
    """``hop_from`` carrier for one dispatch (column, then ``record_json``)."""
    row = conn.execute(
        "SELECT hop_from, record_json FROM cursor_sdk_dispatches WHERE dispatch_id=?",
        (dispatch_id,),
    ).fetchone()
    if row is None:
        return None
    from services.git_integration_worker.cursor_sdk_work_key_gate import (
        lineage_carriers_from_record,
    )

    column = str(row["hop_from"] or "").strip() or None
    _nest, hop_json = lineage_carriers_from_record(row["record_json"])
    return column or hop_json


def _hop_lineage_shares_anchor(
    conn: sqlite3.Connection, *, peer_id: str, hop_anchor: str
) -> bool:
    """True when ``peer_id`` and ``hop_anchor`` are on the same conductor hop chain."""
    if not peer_id or not hop_anchor:
        return False
    if peer_id == hop_anchor:
        return True

    def _reaches(start: str, target: str) -> bool:
        current = start
        seen: set[str] = set()
        for _ in range(_HOP_LINEAGE_WALK_MAX):
            if not current or current in seen:
                return False
            if current == target:
                return True
            seen.add(current)
            parent = _ledger_row_hop_from(conn, current)
            if not parent or parent == "spawn-parent":
                return False
            current = parent
        return False

    return _reaches(peer_id, hop_anchor) or _reaches(hop_anchor, peer_id)


def _resume_parent_work_key_exempt(conn: sqlite3.Connection, *, resume_of: str) -> bool:
    """True when the ``resume_of`` parent is a lineage the child may re-enter.

    Two parent shapes qualify: a bridge-death failure stamped ``resume_eligible``
    (``bridge_read_timeout``), and a ``park_for_restart`` row (``park_kind`` set).
    Both hold their ``work_key`` open on purpose — the child is the same work,
    not a competing admit — so the work-identity gate must not 409 it.
    """
    row = conn.execute(
        "SELECT record_json, park_kind FROM cursor_sdk_dispatches WHERE dispatch_id=?",
        (resume_of,),
    ).fetchone()
    if row is None:
        return False
    if row["park_kind"]:
        return True
    try:
        data = json.loads(row["record_json"] or "{}")
    except json.JSONDecodeError:
        return False
    if not isinstance(data, dict) or not data.get("resume_eligible"):
        return False
    return str(data.get("bridge_death_degraded_reason") or "") == "bridge_read_timeout"


def _stamp_hand_park_resume(
    conn: sqlite3.Connection, *, parent_id: str, child_id: str
) -> None:
    """Close an open park hold when a hand ``resume_of`` admits.

    Covers ``park_for_restart`` and ``await_cdp_reply`` (friction 34156).
    GIW auto-resume stamps ``park_resumed_by`` from ``mark_park_resumed`` after
    its own admit returns success. This helper is the hand-admit path only;
    the caller skips ``admitted_via`` in {giw_park_resume, giw_await_reply_resume}
    so a post-admit refusal does not close the park. A caller admit never
    reached the GIW stamp, so the cancelled parent kept the work key and later
    plain admits 409'd. This UPDATE shares the child admit transaction; a later
    conflict rolls it back.
    """
    conn.execute(
        "UPDATE cursor_sdk_dispatches SET park_resumed_by=? "
        "WHERE dispatch_id=? AND park_kind IN ('park_for_restart','await_cdp_reply') "
        "AND park_resumed_by IS NULL "
        "AND (park_expires_at IS NULL OR park_expires_at > ?)",
        (child_id, parent_id, _now()),
    )


def _migrate_park_columns(conn: sqlite3.Connection) -> None:
    """Additive ``park_*`` columns + open-park partial index (steer-restart v1).

    Runs after the table-rebuild migrations so a rebuild on an old database
    cannot drop these columns; no status-vocabulary change — a parked row is
    terminal ``cancelled`` and the lineage continues through ``resume_of``.
    """
    cols = {r["name"] for r in conn.execute("PRAGMA table_info(cursor_sdk_dispatches)")}
    for col in (
        "park_kind",
        "park_intent_id",
        "parked_at",
        "park_resumed_by",
        "park_expires_at",
    ):
        _add_column_if_missing(conn, cols, col, "TEXT")
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_sdk_dispatch_park_open "
        "ON cursor_sdk_dispatches(park_kind) "
        "WHERE park_kind IS NOT NULL AND park_resumed_by IS NULL"
    )


def _column_ddl(col: sqlite3.Row) -> str:
    """Render one ``PRAGMA table_info`` row as a CREATE TABLE column clause."""
    name = str(col["name"])
    if name == "status":
        return f"status TEXT NOT NULL CHECK (status IN ({_STATUS_CHECK}))"
    if name == "terminal_status":
        return (
            "terminal_status TEXT CHECK (terminal_status IN ("
            f"{_TERMINAL_STATUS_CHECK}))"
        )
    parts = [name, str(col["type"] or "TEXT")]
    if int(col["pk"] or 0):
        parts.append("PRIMARY KEY")
    elif int(col["notnull"] or 0):
        parts.append("NOT NULL")
    default = col["dflt_value"]
    if default is not None:
        parts.append(f"DEFAULT {default}")
    return " ".join(parts)


def _migrate_claimed_status(conn: sqlite3.Connection) -> None:
    """Widen the status CHECK with ``claimed`` when an older database lacks it.

    SQLite cannot ALTER a CHECK. This rebuild copies every column and recreates
    every explicit index captured from ``sqlite_master`` before the drop. A
    database whose table SQL already names ``claimed`` is left untouched, so a
    second call is a no-op. ``_ACTIVE_IDENTITY_STATUSES`` is not widened.
    """
    row = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type='table' AND name='cursor_sdk_dispatches'"
    ).fetchone()
    if row is None or row["sql"] is None or "'claimed'" in row["sql"]:
        return
    index_sql = [
        str(idx["sql"])
        for idx in conn.execute(
            "SELECT sql FROM sqlite_master WHERE type='index' "
            "AND tbl_name='cursor_sdk_dispatches' AND sql IS NOT NULL"
        ).fetchall()
        if idx["sql"]
    ]
    cols = list(conn.execute("PRAGMA table_info(cursor_sdk_dispatches)"))
    col_names = [str(col["name"]) for col in cols]
    col_ddl = ",\n            ".join(_column_ddl(col) for col in cols)
    name_list = ", ".join(col_names)
    conn.execute("PRAGMA foreign_keys=OFF")
    if not conn.in_transaction:
        conn.execute("BEGIN IMMEDIATE")
    conn.execute(
        f"CREATE TABLE cursor_sdk_dispatches_claim (\n            {col_ddl}\n        )"
    )
    conn.execute(
        f"INSERT INTO cursor_sdk_dispatches_claim ({name_list}) "
        f"SELECT {name_list} FROM cursor_sdk_dispatches"
    )
    conn.execute("DROP TABLE cursor_sdk_dispatches")
    conn.execute(
        "ALTER TABLE cursor_sdk_dispatches_claim RENAME TO cursor_sdk_dispatches"
    )
    for sql in index_sql:
        conn.execute(sql)
    conn.commit()
    conn.execute("PRAGMA foreign_keys=ON")


def _migrate_active_lease_index(conn: sqlite3.Connection) -> None:
    """Partial index for write-lease holder lookups on the drain probe path (a:37853).

    ``lease_snapshot`` filtered ``lease_key`` + ``status IN ('admitted','running')``
    with a full SCAN of the fat ``record_json`` table (~190ms × 2 per
    ``/active-work``). Queued/parked already had lease partial indexes; active
    holders did not.
    """
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_sdk_dispatch_active_lease "
        "ON cursor_sdk_dispatches(lease_key, status) "
        "WHERE status IN ('admitted', 'running')"
    )


def _migrate_cancelled_status(conn: sqlite3.Connection) -> None:
    """Add ``cancelled`` terminal + ``work_fingerprint`` via table rebuild."""
    row = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type='table' AND name='cursor_sdk_dispatches'"
    ).fetchone()
    if row is None or row["sql"] is None:
        return
    cols = {r["name"] for r in conn.execute("PRAGMA table_info(cursor_sdk_dispatches)")}
    needs_cancelled = "'cancelled'" not in row["sql"]
    needs_fingerprint = "work_fingerprint" not in cols
    if not needs_cancelled and not needs_fingerprint:
        return
    if needs_fingerprint and not needs_cancelled:
        _add_column_if_missing(conn, cols, "work_fingerprint", "TEXT")
        rows = conn.execute(
            "SELECT dispatch_id, thread_id, packet_path, record_json, read_only "
            "FROM cursor_sdk_dispatches"
        ).fetchall()
        for r in rows:
            wf = _work_fingerprint_from_record_json(
                thread_id=r["thread_id"],
                packet_path=r["packet_path"],
                record_json=r["record_json"] or "{}",
                read_only=bool(r["read_only"]),
            )
            if wf:
                conn.execute(
                    "UPDATE cursor_sdk_dispatches SET work_fingerprint=? "
                    "WHERE dispatch_id=?",
                    (wf, r["dispatch_id"]),
                )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_sdk_dispatch_work_fingerprint_active "
            "ON cursor_sdk_dispatches(work_fingerprint, status) "
            "WHERE status IN ('queued','admitted','running') "
            "AND work_fingerprint IS NOT NULL"
        )
        return
    has_work_key = "work_key" in cols
    has_lease_key = "lease_key" in cols
    work_key_select = "work_key" if has_work_key else "NULL"
    lease_key_select = "lease_key" if has_lease_key else "NULL"
    conn.executescript(
        f"""
        CREATE TABLE cursor_sdk_dispatches_v6 (
            dispatch_id        TEXT PRIMARY KEY,
            fingerprint        TEXT NOT NULL,
            thread_id          TEXT NOT NULL,
            execution_id       TEXT,
            caller_agent       TEXT,
            resolved_model     TEXT NOT NULL,
            packet_path        TEXT,
            message_present    INTEGER NOT NULL DEFAULT 0,
            state_root         TEXT,
            sdk_agent_id       TEXT,
            sdk_run_id         TEXT,
            status             TEXT NOT NULL CHECK (
                status IN ({_STATUS_CHECK})
            ),
            started_at         TEXT,
            last_heartbeat_at  TEXT,
            terminal_status    TEXT CHECK (terminal_status IN ({_TERMINAL_STATUS_CHECK})),
            terminal_at        TEXT,
            record_json        TEXT NOT NULL DEFAULT '{{}}',
            wt_baseline        TEXT,
            contract           TEXT,
            source_repo        TEXT,
            read_only          INTEGER NOT NULL DEFAULT 0,
            worker_instance    TEXT,
            queued_at          TEXT,
            source_ref         TEXT,
            park_child_dispatch_id TEXT,
            lease_key          TEXT,
            work_key           TEXT,
            work_fingerprint   TEXT
        );
        INSERT INTO cursor_sdk_dispatches_v6 (
            dispatch_id, fingerprint, thread_id, execution_id, caller_agent,
            resolved_model, packet_path, message_present, state_root,
            sdk_agent_id, sdk_run_id, status, started_at, last_heartbeat_at,
            terminal_status, terminal_at, record_json, wt_baseline, contract,
            source_repo, read_only, worker_instance, queued_at, source_ref,
            park_child_dispatch_id, lease_key, work_key, work_fingerprint
        )
        SELECT
            dispatch_id, fingerprint, thread_id, execution_id, caller_agent,
            resolved_model, packet_path, message_present, state_root,
            sdk_agent_id, sdk_run_id, status, started_at, last_heartbeat_at,
            terminal_status, terminal_at, record_json, wt_baseline, contract,
            source_repo, read_only, worker_instance, queued_at, source_ref,
            park_child_dispatch_id, {lease_key_select}, {work_key_select}, NULL
        FROM cursor_sdk_dispatches;
        DROP TABLE cursor_sdk_dispatches;
        ALTER TABLE cursor_sdk_dispatches_v6 RENAME TO cursor_sdk_dispatches;
        CREATE INDEX IF NOT EXISTS idx_sdk_dispatch_running
            ON cursor_sdk_dispatches(status) WHERE status = 'running';
        CREATE INDEX IF NOT EXISTS idx_sdk_dispatch_execution
            ON cursor_sdk_dispatches(execution_id);
        CREATE INDEX IF NOT EXISTS idx_sdk_dispatch_parked
            ON cursor_sdk_dispatches(source_repo, status)
            WHERE status = 'parked_waiting';
        CREATE INDEX IF NOT EXISTS idx_sdk_dispatch_queued_lease
            ON cursor_sdk_dispatches(lease_key, worker_instance, status)
            WHERE status = 'queued';
        CREATE INDEX IF NOT EXISTS idx_sdk_dispatch_parked_lease
            ON cursor_sdk_dispatches(lease_key, status)
            WHERE status = 'parked_waiting';
        CREATE INDEX IF NOT EXISTS idx_sdk_dispatch_source_ref_active
            ON cursor_sdk_dispatches(source_ref, status)
            WHERE status IN ('queued','admitted','running');
        CREATE INDEX IF NOT EXISTS idx_sdk_dispatch_work_key_active
            ON cursor_sdk_dispatches(work_key, status)
            WHERE status IN ('queued','admitted','running');
        CREATE INDEX IF NOT EXISTS idx_sdk_dispatch_work_fingerprint_active
            ON cursor_sdk_dispatches(work_fingerprint, status)
            WHERE status IN ('queued','admitted','running')
            AND work_fingerprint IS NOT NULL;
        """
    )
    rows = conn.execute(
        "SELECT dispatch_id, thread_id, packet_path, record_json, read_only "
        "FROM cursor_sdk_dispatches"
    ).fetchall()
    for r in rows:
        wf = _work_fingerprint_from_record_json(
            thread_id=r["thread_id"],
            packet_path=r["packet_path"],
            record_json=r["record_json"] or "{}",
            read_only=bool(r["read_only"]),
        )
        if wf:
            conn.execute(
                "UPDATE cursor_sdk_dispatches SET work_fingerprint=? "
                "WHERE dispatch_id=?",
                (wf, r["dispatch_id"]),
            )


def _migrate_packet_kind_to_contract(conn: sqlite3.Connection) -> None:
    """Re-key legacy ``sketch`` / ``record_json.packet_kind`` rows."""
    logger = get_logger(__name__)
    migrated = 0
    rows = conn.execute(
        "SELECT dispatch_id, contract, record_json FROM cursor_sdk_dispatches "
        "WHERE contract = 'sketch' OR record_json LIKE '%packet_kind%'"
    ).fetchall()
    for row in rows:
        dispatch_id = row["dispatch_id"]
        contract = (row["contract"] or "").strip().lower()
        try:
            data = json.loads(row["record_json"] or "{}")
        except json.JSONDecodeError:
            data = {}
        packet_kind = data.pop("packet_kind", None)
        record_changed = bool(packet_kind is not None)
        new_contract = contract
        if contract == "sketch":
            if packet_kind == "conductor":
                new_contract = "conductor"
            elif packet_kind in ("implement", "wrap", "sketch"):
                new_contract = str(packet_kind)
            elif data.get("handoff_contract") in ("conductor", "sketch", "none"):
                new_contract = str(data["handoff_contract"])
            elif data.get("source_ref", "").startswith("todo:"):
                new_contract = "sketch"
            else:
                new_contract = "freeform"
        if new_contract != contract:
            conn.execute(
                "UPDATE cursor_sdk_dispatches SET contract=? WHERE dispatch_id=?",
                (new_contract, dispatch_id),
            )
            migrated += 1
        if record_changed:
            conn.execute(
                "UPDATE cursor_sdk_dispatches SET record_json=? WHERE dispatch_id=?",
                (json.dumps(data, sort_keys=True, separators=(",", ":")), dispatch_id),
            )
            if new_contract == contract:
                migrated += 1
    if migrated:
        logger.info(
            "cursor_sdk_dispatches: migrated %d sketch/packet_kind row(s)",
            migrated,
        )


def _migrate_memo_columns(conn: sqlite3.Connection) -> None:
    """Opt-in closeout-memo outbox columns. Additive; safe to re-run."""
    cols = {r["name"] for r in conn.execute("PRAGMA table_info(cursor_sdk_dispatches)")}
    _add_column_if_missing(conn, cols, "wake_lane", "TEXT")
    _add_column_if_missing(conn, cols, "memo_state", "TEXT")
    _add_column_if_missing(conn, cols, "memo_next_at", "REAL")
    _add_column_if_missing(conn, cols, "memo_attempts", "INTEGER NOT NULL DEFAULT 0")
    _add_column_if_missing(conn, cols, "memo_claim_gen", "INTEGER NOT NULL DEFAULT 0")
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_sdk_dispatch_memo_owed "
        "ON cursor_sdk_dispatches(memo_next_at) WHERE memo_state = 'owed'"
    )


def _add_column_if_missing(
    conn: sqlite3.Connection, cols: set[str], name: str, decl: str
) -> None:
    """Add a ledger column once.

    Concurrent first-touch of a fresh DB races the PRAGMA snapshot: two
    connections both observe the column missing and both ALTER. The loser
    raises ``duplicate column name`` (``source_repo``, ``lease_key``, park
    columns); that is success, not a failed mint.
    """
    if name in cols:
        return
    try:
        conn.execute(f"ALTER TABLE cursor_sdk_dispatches ADD COLUMN {name} {decl}")
    except sqlite3.OperationalError as exc:
        if "duplicate column" not in str(exc).lower():
            raise
    cols.add(name)


class CursorDispatchLedger:
    """Durable singleton; survives worker restart. DB methods are sync (F1)."""

    _instance: CursorDispatchLedger | None = None
    _instance_lock = threading.Lock()

    def __init__(self) -> None:
        # Live in-process task handles (NOT persistable): dispatch_id -> Task.
        self._tasks: dict[str, asyncio.Task[Any]] = {}
        # Pin DB path at construction; in-swap shells re-resolve via
        # ``CURSOR_SDK_DISPATCH_LEDGER`` / ``operator_real_home()``, not ``HOME``.
        self._db_path: Path = _ledger_path()
        with self._connect() as conn:
            conn.executescript(_DDL)
            cols = {
                r["name"]
                for r in conn.execute("PRAGMA table_info(cursor_sdk_dispatches)")
            }
            _add_column_if_missing(conn, cols, "caller_agent", "TEXT")
            _add_column_if_missing(conn, cols, "wt_baseline", "TEXT")
            _add_column_if_missing(conn, cols, "contract", "TEXT")
            _add_column_if_missing(conn, cols, "source_repo", "TEXT")
            _add_column_if_missing(
                conn, cols, "read_only", "INTEGER NOT NULL DEFAULT 0"
            )
            _add_column_if_missing(conn, cols, "worker_instance", "TEXT")
            _add_column_if_missing(conn, cols, "queued_at", "TEXT")
            _add_column_if_missing(conn, cols, "source_ref", "TEXT")
            _add_column_if_missing(conn, cols, "work_key", "TEXT")
            _add_column_if_missing(conn, cols, "resume_of", "TEXT")
            for col, decl in (
                ("identity_class", "TEXT"),
                ("work_key_seq", "INTEGER"),
                ("packet_kind", "TEXT"),
                ("lineage_depth", "INTEGER"),
                ("hop_from", "TEXT"),
                ("nest_under", "TEXT"),
            ):
                _add_column_if_missing(conn, cols, col, decl)
            _migrate_packet_kind_to_contract(conn)
            _migrate_queued_status(conn)
            _migrate_parked_waiting_status(conn)
            _migrate_lease_key_column(conn)
            _migrate_cancelled_status(conn)
            _migrate_park_columns(conn)
            _migrate_memo_columns(conn)
            _add_column_if_missing(conn, cols, "claim_expires_at", "TEXT")
            _add_column_if_missing(conn, cols, "lease_epoch", "INTEGER")
            _migrate_claimed_status(conn)
            _migrate_active_lease_index(conn)
            from services.git_integration_worker.cursor_sdk_land_lease import (
                ensure_land_lease_schema,
            )

            ensure_land_lease_schema(conn)
            from services.git_integration_worker.cse_session_holders import (
                boot_reconcile,
            )
            from services.git_integration_worker.cse_session_holders import (
                ensure_schema as ensure_cse_holders_schema,
            )

            ensure_cse_holders_schema(conn)
            try:
                boot_reconcile(conn)
            except Exception as exc:
                logger.warning("cse holder boot_reconcile skipped: %s", exc)
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_sdk_dispatch_queued "
                "ON cursor_sdk_dispatches(source_repo, worker_instance, status) "
                "WHERE status = 'queued'"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_sdk_dispatch_source_ref_active "
                "ON cursor_sdk_dispatches(source_ref, status) "
                "WHERE status IN ('queued','admitted','running')"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_sdk_dispatch_work_key_active "
                "ON cursor_sdk_dispatches(work_key, status) "
                f"WHERE status IN ({_ACTIVE_IDENTITY_STATUSES})"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_sdk_dispatch_work_key_claimed "
                "ON cursor_sdk_dispatches(work_key) WHERE status='claimed'"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_sdk_dispatch_work_key_started "
                "ON cursor_sdk_dispatches(work_key, started_at)"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_sdk_dispatch_work_fingerprint_active "
                "ON cursor_sdk_dispatches(work_fingerprint, status) "
                "WHERE status IN ('queued','admitted','running') "
                "AND work_fingerprint IS NOT NULL"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_sdk_dispatch_resume_of "
                "ON cursor_sdk_dispatches(resume_of)"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_sdk_dispatch_parked "
                "ON cursor_sdk_dispatches(source_repo, status) "
                "WHERE status = 'parked_waiting'"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_sdk_dispatch_nest_under "
                "ON cursor_sdk_dispatches(nest_under) "
                "WHERE nest_under IS NOT NULL AND nest_under != ''"
            )

    def _connect(self):
        return _connect(self._db_path)

    def _resolved_db_path(self) -> str:
        return str(Path(self._db_path).resolve())

    @classmethod
    def instance(cls) -> CursorDispatchLedger:
        inst = cls._instance
        if inst is not None:
            return inst
        with cls._instance_lock:
            inst = cls._instance
            if inst is None:
                inst = cls()
                cls._instance = inst
            return inst

    @staticmethod
    def fingerprint(req: CursorDispatchRequest) -> str:
        payload = {
            "thread_id": req.thread_id,
            "model": req.model,
            "dispatch_id": req.dispatch_id,
            "execution_id": req.execution_id,
            "packet_path": req.packet_path,
            "message": req.message,
            "read_only": req.read_only,
            "sdk_mode": req.sdk_mode,
        }
        canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(canonical.encode()).hexdigest()

    @staticmethod
    def work_fingerprint(req: CursorDispatchRequest) -> str | None:
        """Content identity excluding dispatch/execution ids (dup gate)."""
        return _work_fingerprint_from_parts(
            thread_id=req.thread_id,
            packet_path=req.packet_path,
            message=req.message,
            read_only=req.read_only,
        )

    def admit(
        self,
        *,
        req: CursorDispatchRequest,
        fingerprint: str,
        execution_id: str | None,
        caller_agent: str | None,
        resolved_model: str,
        admission: CursorDispatchResponse,
        wt_baseline: str | None = None,
        contract: str | None = None,
        source_repo: str | None = None,
        lease_key: str | None = None,
        read_only: bool = False,
        worker_instance: str | None = None,
        source_ref: str | None = None,
        work_key: str | None = None,
        force: bool = False,
        queue_for_pending_intent: bool = False,
        nest_under: str | None = None,
        refuse_if_lease_held: bool = False,
        concurrency_posture: str | None = None,
        write_lease_slot_limit: int = 1,
        isolation_materialized: bool | None = None,
        hop_seq: int | None = None,
        hop_from: str | None = None,
        hop_reason: str | None = None,
        hop_declared: bool | None = None,
        identity_class: str | None = None,
        packet_kind: str | None = None,
        lineage_depth: int | None = None,
        work_key_seq: int | None = None,
        hop_park_release: bool = False,
        claim_id: str | None = None,
    ) -> CursorDispatchResponse | None:
        """Durable idempotency (F2). Returns cached admission on hit, None on first
        admitted insert, or a queued ticket when the write-lease is held.
        ``queue_for_pending_intent`` inserts ``queued`` even when the lease is
        free and does not park a nest parent. ``force`` does not skip it.

        Work-identity gate (contract-agnostic): when ``identity_class != adhoc``,
        ``work_key`` is set, and ``force`` is false, a peer row with the same
        ``work_key`` and status in ``{queued,admitted,running,parked_waiting}``,
        an open restart park, or an unexpired ``claimed`` row
        raises ``SourceRefConflict`` without inserting. A request ``claim_id``
        that is that claimed row does not block (the house successor). ``force``
        skips the gate, including claims. Lineage exemptions:
        ``nest_under == holder``, terminal ``resume_of`` / ``hop_from`` same key.
        A hand ``resume_of`` of an open ``park_for_restart`` row stamps
        ``park_resumed_by`` in that same transaction. ``giw_park_resume``
        does not; ``mark_park_resumed`` still stamps that path after success.
        The SELECT and INSERT share ``BEGIN IMMEDIATE``.

        Nest park: when ``nest_under`` names the live write-lease holder for
        ``lease_key``, that parent is moved to ``parked_waiting`` and the
        child inserts as ``admitted``.

        ``resume_of`` does not enter that park. When ``req.caller_dispatch_id``
        is a live non-read_only holder of the same lease, admit raises
        ``ResumeBehindCaller`` before INSERT. A missing or foreign caller id
        still queues. Read from the request, not a separate kwarg.

        Raises ``DispatchConflict`` on fingerprint mismatch."""
        self._inherit_resume_wake_lane(req)
        record_json = _dispatch_record_json(req)
        content_wf = self.work_fingerprint(req)
        if req.force and getattr(req, "force_reason", None):
            try:
                data = json.loads(record_json)
            except json.JSONDecodeError:
                data = {}
            if isinstance(data, dict):
                data["force_reason"] = req.force_reason
                record_json = json.dumps(data, sort_keys=True, separators=(",", ":"))
        if concurrency_posture:
            from services.git_integration_worker.cursor_sdk_concurrency_posture import (
                stamp_posture_on_record_json,
            )

            record_json = stamp_posture_on_record_json(record_json, concurrency_posture)  # type: ignore[arg-type]
        if isolation_materialized is not None:
            from services.git_integration_worker.cursor_sdk_concurrency_posture import (
                stamp_isolation_on_record_json,
            )

            record_json = stamp_isolation_on_record_json(
                record_json,
                isolation_materialized=isolation_materialized,
            )
        hop_triplet = (hop_seq, hop_from, hop_reason)
        is_conductor_admit = str(contract or "").lower() == "conductor"
        if any(v is not None for v in hop_triplet) and not is_conductor_admit:
            if not all(v is not None for v in hop_triplet):
                raise ValueError(
                    "admit hop kwargs require hop_seq, hop_from, and hop_reason together"
                )
            from services.git_integration_worker.cursor_sdk_ledger_hop import (
                stamp_hop_on_record_json,
            )

            record_json = stamp_hop_on_record_json(
                record_json,
                hop_seq=hop_seq,  # type: ignore[arg-type]
                hop_from=hop_from,  # type: ignore[arg-type]
                hop_reason=hop_reason,  # type: ignore[arg-type]
                hop_declared=hop_declared,
            )
        writer_key = _resolve_lease_key(lease_key=lease_key, source_repo=source_repo)
        from services.git_integration_worker.cursor_sdk_conductor_park_gate import (
            OPEN_RESTART_PARK_SQL,
            emit_after_commit,
            refuse_parked_conductor_mission,
            release_linked_no_progress_park,
            release_mission_parks,
        )

        park_emits: list = []
        g5_nest_pin: dict[str, Any] | None = None
        with emit_after_commit(park_emits), self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            existing = conn.execute(
                "SELECT dispatch_id, fingerprint, status, thread_id, resolved_model, "
                "queued_at, source_repo, lease_key FROM cursor_sdk_dispatches WHERE dispatch_id = ?",
                (req.dispatch_id,),
            ).fetchone()
            if existing is not None:
                if existing["fingerprint"] != fingerprint:
                    raise DispatchConflict(
                        f"dispatch_id {req.dispatch_id!r} already admitted with "
                        "different payload fingerprint"
                    )
                if existing["status"] == _STATUS_QUEUED:
                    existing_key = _resolve_lease_key(
                        lease_key=existing["lease_key"],
                        source_repo=existing["source_repo"],
                    )
                    pos = self._queue_position_conn(
                        conn,
                        dispatch_id=req.dispatch_id,
                        lease_key=existing_key,
                        worker_instance=worker_instance,
                    )
                    holder = _holder_projection(
                        _fetch_write_lease_holder_conn(conn, lease_key=existing_key)
                    )
                    return _response_from_row(
                        existing,
                        admission=admission,
                        queue_position=pos,
                        holder=holder,
                    )
                return _response_from_row(existing, admission=admission)
            from services.git_integration_worker.cursor_sdk_work_key_gate import (
                count_root_rows_24h,
                holder_kind_from_row,
                is_root_row,
                lineage_depth_for_parent,
                steer_for_holder,
                work_key_seq_cap,
            )

            effective_nest = nest_under or req.nest_under
            effective_hop = hop_from or req.hop_from
            effective_work_key = work_key or (
                source_ref if identity_class != "adhoc" else None
            )
            computed_seq = work_key_seq
            effective_lineage_depth = lineage_depth
            if effective_lineage_depth is None:
                parent_carrier = req.resume_of or effective_nest or effective_hop
                if parent_carrier:
                    effective_lineage_depth = lineage_depth_for_parent(
                        conn, parent_carrier
                    )
                else:
                    effective_lineage_depth = 0
            is_root = is_root_row(
                resume_of=req.resume_of,
                nest_under=effective_nest,
                hop_from=effective_hop,
            )
            computed_seq = work_key_seq
            if effective_work_key and is_root and identity_class != "adhoc":
                prior_roots = count_root_rows_24h(
                    conn,
                    work_key=effective_work_key,
                    exclude_dispatch_id=req.dispatch_id,
                )
                computed_seq = prior_roots + 1
                cap = work_key_seq_cap()
                if computed_seq > cap and not force:
                    raise RemintCapExceeded(
                        work_key=effective_work_key,
                        work_key_seq=computed_seq,
                        cap=cap,
                    )
            elif effective_work_key and not is_root and work_key_seq is None:
                parent_id = req.resume_of or effective_nest or effective_hop
                if parent_id:
                    parent_row = conn.execute(
                        "SELECT work_key_seq FROM cursor_sdk_dispatches "
                        "WHERE dispatch_id=?",
                        (parent_id,),
                    ).fetchone()
                    if parent_row is not None:
                        computed_seq = parent_row["work_key_seq"]

            if identity_class != "adhoc" and effective_work_key and not force:
                gate_now = _now()
                peer = conn.execute(
                    "SELECT dispatch_id, thread_id, status, contract, packet_kind, "
                    "record_json, work_key, lease_epoch FROM cursor_sdk_dispatches "
                    "WHERE work_key=? AND dispatch_id<>? "
                    f"AND (status IN ({_ACTIVE_IDENTITY_STATUSES}) "
                    f"OR {OPEN_RESTART_PARK_SQL} "
                    "OR (status='claimed' AND claim_expires_at > ?)) "
                    "AND NOT (? IS NOT NULL AND status='claimed' AND dispatch_id = ?) "
                    "LIMIT 1",
                    (
                        effective_work_key,
                        req.dispatch_id,
                        gate_now,
                        gate_now,
                        claim_id,
                        claim_id,
                    ),
                ).fetchone()
                if peer is not None:
                    exempt = False
                    if (
                        claim_id
                        and peer["status"] == "claimed"
                        and peer["dispatch_id"] == claim_id
                        and peer["work_key"] == effective_work_key
                    ):
                        exempt = True
                    if nest_under and peer["dispatch_id"] == nest_under:
                        exempt = True
                    if req.resume_of and _resume_parent_work_key_exempt(
                        conn, resume_of=req.resume_of
                    ):
                        exempt = True
                    if req.resume_of:
                        term = conn.execute(
                            "SELECT work_key, terminal_status FROM "
                            "cursor_sdk_dispatches WHERE dispatch_id=?",
                            (req.resume_of,),
                        ).fetchone()
                        if (
                            term is not None
                            and term["terminal_status"] is not None
                            and term["work_key"] == effective_work_key
                        ):
                            exempt = True
                    if effective_hop:
                        term = conn.execute(
                            "SELECT work_key, terminal_status FROM "
                            "cursor_sdk_dispatches WHERE dispatch_id=?",
                            (effective_hop,),
                        ).fetchone()
                        if (
                            term is not None
                            and term["terminal_status"] is not None
                            and term["work_key"] == effective_work_key
                        ):
                            peer_id = str(peer["dispatch_id"] or "")
                            if peer_id == effective_hop or _hop_lineage_shares_anchor(
                                conn,
                                peer_id=peer_id,
                                hop_anchor=effective_hop,
                            ):
                                exempt = True
                    if not exempt:
                        raise SourceRefConflict(
                            source_ref=source_ref,
                            work_key=effective_work_key,
                            holder_dispatch_id=peer["dispatch_id"],
                            holder_thread_id=peer["thread_id"],
                            holder_kind=holder_kind_from_row(peer),
                            steer=steer_for_holder(
                                holder_dispatch_id=peer["dispatch_id"],
                                holder_thread_id=peer["thread_id"],
                            ),
                            holder_surface=_holder_surface_from_record(
                                peer["record_json"]
                            ),
                            lease_epoch=_lease_epoch_from_row(peer)
                            if _lease_epoch_from_row(peer) is not None
                            else (
                                _lease_epoch_max(conn, work_key=effective_work_key)
                                if effective_work_key
                                else None
                            ),
                        )
            if is_conductor_admit and req.generation_options is not None:
                try:
                    validate_conductor_generation_options(req.generation_options)
                except ProtocolError as exc:
                    _emit_impresario_admit_refused(
                        work_key=effective_work_key,
                        code=str(exc.code),
                        message=str(exc.message),
                        dispatch_id=req.dispatch_id,
                    )
                    raise
            insert_lease_epoch: int | None = None
            if (
                is_conductor_admit
                and is_root
                and effective_work_key
                and identity_class != "adhoc"
            ):
                insert_lease_epoch = bump_lease_epoch_conn(
                    conn, work_key=effective_work_key
                )
            if req.resume_of:
                from services.git_integration_worker.cursor_sdk_await_reply_gate import (
                    refuse_if_await_resume_taken,
                )

                refuse_if_await_resume_taken(
                    conn, parent_id=req.resume_of, child_id=req.dispatch_id
                )
            if req.resume_of and req.admitted_via not in (
                "giw_park_resume",
                "giw_await_reply_resume",
            ):
                # GIW stamps in mark_park_resumed after the route returns
                # success. Stamping here would close the park on a post-admit
                # refusal (drain) onto a child the route did not accept.
                _stamp_hand_park_resume(
                    conn, parent_id=req.resume_of, child_id=req.dispatch_id
                )
            if content_wf and not force:
                fp_peer = conn.execute(
                    "SELECT dispatch_id, thread_id FROM cursor_sdk_dispatches "
                    "WHERE work_fingerprint=? AND dispatch_id<>? "
                    "AND status IN ('queued','admitted','running') LIMIT 1",
                    (content_wf, req.dispatch_id),
                ).fetchone()
                if fp_peer is not None:
                    raise SourceRefConflict(
                        source_ref=source_ref,
                        work_key=work_key,
                        work_fingerprint=content_wf,
                        holder_dispatch_id=fp_peer["dispatch_id"],
                        holder_thread_id=fp_peer["thread_id"],
                    )
            insert_status = _STATUS_ADMITTED
            queued_at: str | None = None
            nested_park_parent: str | None = None
            if queue_for_pending_intent:
                # Pending restart intent: do not start, and do not park the
                # parent. The route returns 202 before try_admit.
                insert_status = _STATUS_QUEUED
                queued_at = _now()
            elif not read_only and writer_key:
                active_row = conn.execute(
                    "SELECT COUNT(*) AS n FROM cursor_sdk_dispatches "
                    "WHERE lease_key=? AND COALESCE(read_only,0)=0 "
                    "AND status IN ('admitted','running') AND dispatch_id<>?",
                    (writer_key, req.dispatch_id),
                ).fetchone()
                active_count = int(active_row["n"]) if active_row else 0
                slot_limit = max(1, int(write_lease_slot_limit))
                from claude_bundles.holder_strings import parse_nest_under_cse

                cse_nest_parent_id = (
                    parse_nest_under_cse(nest_under) if nest_under else None
                )
                sdk_nest_bypass = nest_under is not None and cse_nest_parent_id is None
                conflict = active_count >= slot_limit and not sdk_nest_bypass
                conflict_holder = None
                if conflict:
                    conflict_holder = conn.execute(
                        "SELECT dispatch_id FROM cursor_sdk_dispatches "
                        "WHERE lease_key=? AND COALESCE(read_only,0)=0 "
                        "AND status IN ('admitted','running') AND dispatch_id<>? "
                        "LIMIT 1",
                        (writer_key, req.dispatch_id),
                    ).fetchone()
                prior_queued = conn.execute(
                    "SELECT dispatch_id FROM cursor_sdk_dispatches "
                    "WHERE lease_key=? AND COALESCE(read_only,0)=0 "
                    "AND status='queued' AND dispatch_id<>? LIMIT 1",
                    (writer_key, req.dispatch_id),
                ).fetchone()
                if nest_under:
                    if nest_under == req.dispatch_id:
                        raise NestDepthExceeded(
                            f"nest_under must not equal child dispatch_id "
                            f"{req.dispatch_id!r}"
                        )
                    from services.git_integration_worker.cse_session_holders import (
                        resolve_nest_parent,
                    )

                    if cse_nest_parent_id is not None:
                        if resolve_nest_parent(conn, cse_nest_parent_id) is None:
                            raise NestParentNotLive(
                                f"nest_under {nest_under!r} CSE parent missing "
                                f"or not in driving|dormant"
                            )
                    else:
                        holder_row = conn.execute(
                            "SELECT dispatch_id, contract FROM cursor_sdk_dispatches "
                            "WHERE lease_key=? AND COALESCE(read_only,0)=0 "
                            "AND status IN ('admitted','running') AND dispatch_id<>? "
                            "LIMIT 1",
                            (writer_key, req.dispatch_id),
                        ).fetchone()
                        if (
                            holder_row is None
                            or nest_under != holder_row["dispatch_id"]
                        ):
                            raise NestParentNotLive(
                                f"nest_under {nest_under!r} is not the live "
                                f"write-lease holder for lease_key {writer_key!r}"
                            )
                        park_stack_depth(
                            conn,
                            nest_under=nest_under,
                            child_dispatch_id=req.dispatch_id,
                        )
                        parked = conn.execute(
                            "UPDATE cursor_sdk_dispatches SET status=?, "
                            "park_child_dispatch_id=? "
                            "WHERE dispatch_id=? AND status IN ('admitted','running')",
                            (
                                _STATUS_PARKED_WAITING,
                                req.dispatch_id,
                                nest_under,
                            ),
                        )
                        if parked.rowcount != 1:
                            raise NestParentNotLive(
                                f"nest_under {nest_under!r} park transition failed"
                            )
                        nested_park_parent = nest_under
                        insert_status = _STATUS_ADMITTED
                        queued_at = None
                        g5_nest_pin = {
                            "parent_dispatch_id": nest_under,
                            "parent_contract": holder_row["contract"],
                            "child_contract": contract,
                            "work_key": effective_work_key,
                            "source_repo": source_repo,
                        }
                if nested_park_parent is None and (
                    (conflict and conflict_holder is not None)
                    or prior_queued is not None
                ):
                    caller_id = (req.caller_dispatch_id or "").strip()
                    if req.resume_of and caller_id:
                        caller_row = conn.execute(
                            "SELECT dispatch_id, thread_id FROM cursor_sdk_dispatches "
                            "WHERE lease_key=? AND COALESCE(read_only,0)=0 "
                            "AND status IN ('admitted','running') AND dispatch_id=?",
                            (writer_key, caller_id),
                        ).fetchone()
                        if caller_row is not None:
                            raise ResumeBehindCaller(
                                lease_key=writer_key or "",
                                holder_dispatch_id=caller_row["dispatch_id"],
                                holder_thread_id=caller_row["thread_id"],
                            )
                    if refuse_if_lease_held:
                        holder = _fetch_write_lease_holder_conn(
                            conn, lease_key=writer_key
                        )
                        projection = _holder_projection(holder)
                        depth_row = conn.execute(
                            "SELECT COUNT(*) AS n FROM cursor_sdk_dispatches "
                            "WHERE lease_key=? AND COALESCE(read_only,0)=0 "
                            "AND status='queued'",
                            (writer_key,),
                        ).fetchone()
                        queue_depth = (
                            int(depth_row["n"]) if depth_row is not None else 0
                        )
                        raise WriteLeaseHeld(
                            lease_key=writer_key or "",
                            holder_dispatch_id=projection["holder_dispatch_id"],
                            holder_thread_id=projection["holder_thread_id"],
                            queue_depth=queue_depth,
                        )
                    insert_status = _STATUS_QUEUED
                    queued_at = _now()
            if (
                hop_park_release
                and not read_only
                and str(contract or "").lower() == "conductor"
            ):
                release_mission_parks(
                    conn,
                    work_key=effective_work_key,
                    thread_id=req.thread_id,
                    caller_agent=str(caller_agent or ""),
                    post_commit_emits=park_emits,
                )
            # a:37748: producer_harvest releases only the hop_from no-progress
            # row. hop_park_release stays false. A remaining park of another
            # reason still raises, and this stamp rolls back with the admit.
            release_linked_no_progress_park(
                conn,
                hop_from=hop_from,
                hop_reason=hop_reason,
                thread_id=req.thread_id,
                work_key=effective_work_key,
                caller_agent=str(caller_agent or ""),
                post_commit_emits=park_emits,
            )
            refuse_parked_conductor_mission(
                conn,
                work_key=effective_work_key,
                thread_id=req.thread_id,
                read_only=read_only,
                contract=contract,
            )
            if (
                insert_status == _STATUS_ADMITTED
                and not nest_under
                and not req.resume_of
                and not read_only
                and req.thread_id
            ):
                occupant = conn.execute(
                    "SELECT dispatch_id, thread_id FROM cursor_sdk_dispatches "
                    "WHERE thread_id=? AND dispatch_id<>? "
                    "AND status IN ('queued','admitted','running','parked_waiting') "
                    "LIMIT 1",
                    (req.thread_id, req.dispatch_id),
                ).fetchone()
                if occupant is not None:
                    raise WorkerThreadOccupied(
                        holder_dispatch_id=occupant["dispatch_id"],
                        holder_thread_id=occupant["thread_id"] or req.thread_id,
                        incoming_dispatch_id=req.dispatch_id,
                    )
            if is_conductor_admit and req.thread_id:
                from services.git_integration_worker.cursor_sdk_conductor_hop_stamp import (
                    apply_hop_lineage_stamp,
                    derive_hop_lineage,
                )
                from services.git_integration_worker.cursor_sdk_ledger_hop import (
                    stamp_hop_on_record_json,
                )

                body_triplet = (
                    {"hop_from": hop_from, "hop_seq": hop_seq, "hop_reason": hop_reason}
                    if all(v is not None for v in hop_triplet)
                    else None
                )
                is_spawn_triplet = hop_reason == "spawn" or hop_from == "spawn-parent"
                if not is_spawn_triplet:
                    lineage = derive_hop_lineage(
                        conn,
                        thread_id=req.thread_id,
                        work_key=effective_work_key,
                        caller_agent=caller_agent,
                        body_triplet=body_triplet,
                        incoming_dispatch_id=req.dispatch_id,
                    )
                    if lineage is not None:
                        record_json = apply_hop_lineage_stamp(
                            conn,
                            incoming_dispatch_id=req.dispatch_id,
                            thread_id=req.thread_id,
                            record_json=record_json,
                            lineage=lineage,
                        )
                    elif body_triplet and all(v is not None for v in hop_triplet):
                        record_json = stamp_hop_on_record_json(
                            record_json,
                            hop_seq=hop_seq,  # type: ignore[arg-type]
                            hop_from=hop_from,  # type: ignore[arg-type]
                            hop_reason=hop_reason,  # type: ignore[arg-type]
                            hop_declared=hop_declared,
                        )
                elif body_triplet and all(v is not None for v in hop_triplet):
                    record_json = stamp_hop_on_record_json(
                        record_json,
                        hop_seq=hop_seq,  # type: ignore[arg-type]
                        hop_from=hop_from,  # type: ignore[arg-type]
                        hop_reason=hop_reason,  # type: ignore[arg-type]
                        hop_declared=hop_declared,
                    )
            conn.execute(
                "INSERT INTO cursor_sdk_dispatches "
                "(dispatch_id, fingerprint, thread_id, execution_id, caller_agent, "
                " resolved_model, packet_path, message_present, status, record_json, "
                " wt_baseline, contract, source_repo, lease_key, read_only, worker_instance, "
                " queued_at, source_ref, work_key, work_fingerprint, resume_of, "
                " identity_class, work_key_seq, packet_kind, lineage_depth, hop_from, "
                " nest_under, wake_lane, lease_epoch) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, "
                "?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    req.dispatch_id,
                    fingerprint,
                    req.thread_id,
                    execution_id,
                    caller_agent,
                    resolved_model,
                    req.packet_path,
                    1 if req.message else 0,
                    insert_status,
                    record_json,
                    wt_baseline,
                    contract,
                    source_repo,
                    writer_key,
                    1 if read_only else 0,
                    worker_instance,
                    queued_at,
                    source_ref,
                    effective_work_key,
                    content_wf,
                    req.resume_of,
                    identity_class,
                    computed_seq,
                    packet_kind,
                    effective_lineage_depth,
                    effective_hop,
                    effective_nest,
                    req.wake_lane,
                    insert_lease_epoch,
                ),
            )
            if insert_lease_epoch is not None and effective_work_key:
                imp_env = (req.generation_options or {}).get("impresario")
                surface = (
                    str(imp_env.get("surface")).strip()
                    if isinstance(imp_env, dict) and imp_env.get("surface")
                    else None
                )
                epoch = insert_lease_epoch
                wk = effective_work_key
                did = req.dispatch_id
                park_emits.append(
                    lambda e=epoch, w=wk, d=did, s=surface: (
                        _emit_impresario_lease_acquired(
                            work_key=w, lease_epoch=e, dispatch_id=d, surface=s
                        )
                    )
                )
            if g5_nest_pin is not None:
                pin_g5_nest_dispatch_id(**g5_nest_pin)
            if nested_park_parent is None and insert_status == _STATUS_QUEUED:
                pos = self._queue_position_conn(
                    conn,
                    dispatch_id=req.dispatch_id,
                    lease_key=writer_key,
                    worker_instance=worker_instance,
                )
                row = conn.execute(
                    "SELECT dispatch_id, fingerprint, status, thread_id, resolved_model, "
                    "queued_at, source_repo, lease_key FROM cursor_sdk_dispatches WHERE dispatch_id=?",
                    (req.dispatch_id,),
                ).fetchone()
                assert row is not None
                holder = _holder_projection(
                    _fetch_write_lease_holder_conn(conn, lease_key=writer_key)
                )
                return _response_from_row(
                    row, admission=admission, queue_position=pos, holder=holder
                )
        return None

    def park_for_nested(self, *, parent_id: str, child_id: str) -> bool:
        """Move parent ``admitted|running`` → ``parked_waiting`` for ``child_id``.

        Returns True when the parent row was parked.
        """
        with self._connect() as conn:
            updated = conn.execute(
                "UPDATE cursor_sdk_dispatches SET status=?, park_child_dispatch_id=? "
                "WHERE dispatch_id=? AND status IN ('admitted','running')",
                (_STATUS_PARKED_WAITING, child_id, parent_id),
            )
            return updated.rowcount == 1

    def restore_from_park(self, *, parent_id: str) -> str | None:
        """Restore a still-live parked parent to ``running``.

        The stamp check and the status write are one ``UPDATE``: a
        ``nest_parent_run_exited`` record stays ``parked_waiting``. Returns
        ``source_repo`` when this call moved the row, else None.
        """
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            cur = conn.execute(
                "UPDATE cursor_sdk_dispatches SET status=?, park_child_dispatch_id=NULL "
                "WHERE dispatch_id=? AND status=? "
                "AND COALESCE(json_extract(record_json, '$.nest_parent_run_exited'), 0) = 0",
                (_STATUS_RUNNING, parent_id, _STATUS_PARKED_WAITING),
            )
            if cur.rowcount != 1:
                return None
            row = conn.execute(
                "SELECT source_repo FROM cursor_sdk_dispatches WHERE dispatch_id=?",
                (parent_id,),
            ).fetchone()
        return row["source_repo"] if row is not None else None

    def find_parked_parent_for_child(
        self, *, child_id: str
    ) -> tuple[str, str | None] | None:
        """Return ``(parent_id, source_repo)`` when a parked parent points at child."""
        with self._connect() as conn:
            row = conn.execute(
                "SELECT dispatch_id, source_repo FROM cursor_sdk_dispatches "
                "WHERE status=? AND park_child_dispatch_id=? LIMIT 1",
                (_STATUS_PARKED_WAITING, child_id),
            ).fetchone()
        if row is None:
            return None
        return row["dispatch_id"], row["source_repo"]

    def find_park_parent_any_status(
        self, *, child_id: str
    ) -> tuple[str, str | None, str] | None:
        """Return ``(parent_id, source_repo, status)`` for any parent with ``park_child``."""
        with self._connect() as conn:
            row = conn.execute(
                "SELECT dispatch_id, source_repo, status FROM cursor_sdk_dispatches "
                "WHERE park_child_dispatch_id=? "
                "ORDER BY CASE status WHEN ? THEN 0 ELSE 1 END, terminal_at DESC "
                "LIMIT 1",
                (child_id, _STATUS_PARKED_WAITING),
            ).fetchone()
        if row is None:
            return None
        return row["dispatch_id"], row["source_repo"], str(row["status"] or "")

    def clear_park_child(self, *, parent_id: str) -> None:
        """Clear ``park_child_dispatch_id`` without changing parent ``status``."""
        with self._connect() as conn:
            conn.execute(
                "UPDATE cursor_sdk_dispatches SET park_child_dispatch_id=NULL "
                "WHERE dispatch_id=?",
                (parent_id,),
            )

    def list_nested_children(self, *, parent_dispatch_id: str) -> list[str]:
        """Return dispatch ids nesting under ``parent_dispatch_id``.

        Merges the indexed ``nest_under`` column with legacy JSON-only rows
        (superset of either path alone). Completed/terminal parents still list
        children — required for ``hop_owed`` / SF1 nested witness.

        When :func:`nest_children_watchdog_pass` is active **for this ledger db**,
        reads use that pass's in-memory index (one prefiltered scan per pass).
        """
        parent = str(parent_dispatch_id or "").strip()
        if not parent:
            return []

        scoped = _nest_children_index.get()
        if scoped is not None:
            db_path, index = scoped
            if db_path == self._resolved_db_path():
                return list(index.by_parent.get(parent, []))

        with self._connect() as conn:
            return _nested_children_uncached(conn, parent=parent)

    def _nest_under_from_row(self, row: Any) -> str | None:
        nested = str(row["nest_under"] or "").strip()
        if nested:
            return nested
        try:
            data = json.loads(row["record_json"] or "{}")
        except json.JSONDecodeError:
            return None
        if isinstance(data, dict):
            text = str(data.get("nest_under") or "").strip()
            return text or None
        return None

    def nest_under_parent_for_child(self, *, child_dispatch_id: str) -> str | None:
        """Terminal conductor parent for a nest child (``nest_under``, not park pointer)."""
        with self._connect() as conn:
            row = conn.execute(
                "SELECT nest_under, record_json FROM cursor_sdk_dispatches "
                "WHERE dispatch_id=?",
                (child_dispatch_id,),
            ).fetchone()
        if row is None:
            return None
        parent_id = self._nest_under_from_row(row)
        if not parent_id:
            return None
        return self._resolve_conductor_nest_parent_lineage(parent_id)

    def _resolve_conductor_nest_parent_lineage(self, dispatch_id: str) -> str | None:
        """Follow ``park_resumed_by`` on cancelled rows toward the conductor anchor."""
        current = dispatch_id
        seen: set[str] = set()
        for _ in range(8):
            if not current or current in seen:
                return None
            seen.add(current)
            with self._connect() as conn:
                row = conn.execute(
                    "SELECT dispatch_id, contract, status, park_resumed_by "
                    "FROM cursor_sdk_dispatches WHERE dispatch_id=?",
                    (current,),
                ).fetchone()
            if row is None:
                return None
            contract = str(row["contract"] or "").lower()
            status = str(row["status"] or "")
            if contract == "conductor" and status in (
                "completed",
                "failed",
                "cancelled",
            ):
                return str(row["dispatch_id"])
            resumed = str(row["park_resumed_by"] or "").strip()
            if status == "cancelled" and resumed:
                current = resumed
                continue
            if contract == "conductor":
                return str(row["dispatch_id"])
            return None
        return None

    def has_parked_parent(
        self, *, lease_key: str | None = None, source_repo: str | None = None
    ) -> bool:
        """True when any ``parked_waiting`` row exists for ``lease_key``."""
        key = _resolve_lease_key(lease_key=lease_key, source_repo=source_repo)
        if not key:
            return False
        with self._connect() as conn:
            row = conn.execute(
                "SELECT 1 FROM cursor_sdk_dispatches "
                "WHERE lease_key=? AND COALESCE(read_only,0)=0 "
                "AND status=? LIMIT 1",
                (key, _STATUS_PARKED_WAITING),
            ).fetchone()
        return row is not None

    def nest_child_depth(self, *, nest_under: str, child_dispatch_id: str) -> int:
        """Return nested child depth for telemetry after a successful nest admit."""
        with self._connect() as conn:
            return park_stack_depth(
                conn,
                nest_under=nest_under,
                child_dispatch_id=child_dispatch_id,
            )

    @staticmethod
    def _queue_position_conn(
        conn: sqlite3.Connection,
        *,
        dispatch_id: str,
        lease_key: str | None = None,
        source_repo: str | None = None,
        worker_instance: str | None = None,
    ) -> int:
        key = _resolve_lease_key(lease_key=lease_key, source_repo=source_repo)
        row = conn.execute(
            "SELECT COUNT(*) AS n FROM cursor_sdk_dispatches "
            "WHERE lease_key=? AND COALESCE(read_only,0)=0 AND status='queued' "
            "AND rowid <= ("
            "  SELECT rowid FROM cursor_sdk_dispatches WHERE dispatch_id=?"
            ")",
            (key, dispatch_id),
        ).fetchone()
        return int(row["n"]) if row is not None else 1

    def read_wt_baseline(self, *, dispatch_id: str) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT wt_baseline FROM cursor_sdk_dispatches WHERE dispatch_id=?",
                (dispatch_id,),
            ).fetchone()
        if row is None or not row["wt_baseline"]:
            return None
        try:
            parsed = json.loads(row["wt_baseline"])
        except json.JSONDecodeError:
            return None
        return parsed if isinstance(parsed, dict) else None

    def read_caller_agent(self, *, dispatch_id: str) -> str | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT caller_agent FROM cursor_sdk_dispatches WHERE dispatch_id=?",
                (dispatch_id,),
            ).fetchone()
        if row is None:
            return None
        value = row["caller_agent"]
        return str(value) if value else None

    def read_read_only(self, *, dispatch_id: str) -> bool:
        """Return the durable ``read_only`` flag recorded at admit time."""
        with self._connect() as conn:
            row = conn.execute(
                "SELECT COALESCE(read_only,0) AS read_only "
                "FROM cursor_sdk_dispatches WHERE dispatch_id=?",
                (dispatch_id,),
            ).fetchone()
        if row is None:
            return False
        return bool(row["read_only"])

    def set_wt_baseline(self, *, dispatch_id: str, wt_baseline: str) -> None:
        with self._connect() as conn:
            conn.execute(
                "UPDATE cursor_sdk_dispatches SET wt_baseline=? WHERE dispatch_id=?",
                (wt_baseline, dispatch_id),
            )

    def mark_running(self, *, dispatch_id: str) -> None:
        with self._connect() as conn:
            conn.execute(
                "UPDATE cursor_sdk_dispatches SET status=?, started_at=? "
                "WHERE dispatch_id=? AND status=?",
                (_STATUS_RUNNING, _now(), dispatch_id, _STATUS_ADMITTED),
            )

    def record_state_root(self, *, dispatch_id: str, state_root: str) -> None:
        with self._connect() as conn:
            conn.execute(
                "UPDATE cursor_sdk_dispatches SET state_root=? WHERE dispatch_id=?",
                (state_root, dispatch_id),
            )

    def record_sdk_identity(
        self, *, dispatch_id: str, agent_id: str | None, run_id: str | None
    ) -> None:
        """F3: capture whatever the SDK exposes; columns nullable."""
        with self._connect() as conn:
            conn.execute(
                "UPDATE cursor_sdk_dispatches SET sdk_agent_id=?, sdk_run_id=? "
                "WHERE dispatch_id=?",
                (agent_id, run_id, dispatch_id),
            )

    def bump_heartbeat(self, *, dispatch_id: str) -> None:
        with self._connect() as conn:
            conn.execute(
                "UPDATE cursor_sdk_dispatches SET last_heartbeat_at=? WHERE dispatch_id=?",
                (_now(), dispatch_id),
            )

    def merge_record_json(self, *, dispatch_id: str, patch: dict[str, Any]) -> None:
        """Shallow-merge ``patch`` into the durable ``record_json`` blob.

        R3 conductor hop reactor merges ``hop_successor``, ``hop_admit_error``,
        and closeout ``hop_declared`` via ``merge_hop_patch`` or this method.

        Takes the write lock (``BEGIN IMMEDIATE``) before it reads, so no other
        connection can commit between this method's read and its write.
        """
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            _merge_record_json_conn(conn, dispatch_id=dispatch_id, patch=patch)

    def merge_record_json_subobject(
        self,
        *,
        dispatch_id: str,
        subkey: str,
        patch: dict[str, Any],
    ) -> None:
        """Shallow-merge ``patch`` into ``record_json[subkey]`` without clobbering it.

        Takes the write lock (``BEGIN IMMEDIATE``) before it reads, so no other
        connection can commit between this method's read and its write.
        """
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            _merge_record_json_subobject_conn(
                conn, dispatch_id=dispatch_id, subkey=subkey, patch=patch
            )

    def cancel_dispatch(
        self,
        *,
        dispatch_id: str,
        cancel_reason: str | None = None,
        cancelled_by: str | None = None,
    ) -> CancelDispatchResult:
        """Operator cancel with CAS + live-task veto (ledger authority)."""
        patch: dict[str, Any] = {}
        if cancel_reason is not None:
            patch["cancel_reason"] = cancel_reason
        if cancelled_by is not None:
            patch["cancelled_by"] = cancelled_by
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT * FROM cursor_sdk_dispatches WHERE dispatch_id=?",
                (dispatch_id,),
            ).fetchone()
            if row is None:
                raise DispatchNotFound(dispatch_id)
            status = row["status"]
            if status in _STATUS_TERMINAL:
                return CancelDispatchResult(
                    outcome="already_terminal",
                    row=_row_to_dict(row),
                )
            if status in (_STATUS_RUNNING, _STATUS_PARKED_WAITING):
                raise NotCancellableRunning(
                    dispatch_id=dispatch_id,
                    status=status,
                    thread_id=row["thread_id"],
                )
            if status == _STATUS_ADMITTED:
                task = self._tasks.get(dispatch_id)
                if task is not None and not task.done():
                    raise NotCancellableRunning(
                        dispatch_id=dispatch_id,
                        status=status,
                        thread_id=row["thread_id"],
                    )
                updated = conn.execute(
                    "UPDATE cursor_sdk_dispatches SET status=?, terminal_status=?, "
                    "terminal_at=? WHERE dispatch_id=? AND status=?",
                    ("cancelled", "cancelled", _now(), dispatch_id, _STATUS_ADMITTED),
                )
                if updated.rowcount != 1:
                    refreshed = conn.execute(
                        "SELECT * FROM cursor_sdk_dispatches WHERE dispatch_id=?",
                        (dispatch_id,),
                    ).fetchone()
                    assert refreshed is not None
                    if refreshed["status"] in _STATUS_TERMINAL:
                        return CancelDispatchResult(
                            outcome="already_terminal",
                            row=_row_to_dict(refreshed),
                        )
                    raise NotCancellableRunning(
                        dispatch_id=dispatch_id,
                        status=str(refreshed["status"]),
                        thread_id=refreshed["thread_id"],
                    )
                if patch:
                    _merge_record_json_conn(conn, dispatch_id=dispatch_id, patch=patch)
                refreshed = conn.execute(
                    "SELECT * FROM cursor_sdk_dispatches WHERE dispatch_id=?",
                    (dispatch_id,),
                ).fetchone()
                assert refreshed is not None
                lease_key = _resolve_lease_key(
                    lease_key=refreshed["lease_key"],
                    source_repo=refreshed["source_repo"],
                )
                return CancelDispatchResult(
                    outcome="cancelled",
                    row=_row_to_dict(refreshed),
                    lease_key=lease_key,
                    needs_promote=bool(lease_key),
                )
            if status == _STATUS_QUEUED:
                updated = conn.execute(
                    "UPDATE cursor_sdk_dispatches SET status=?, terminal_status=?, "
                    "terminal_at=? WHERE dispatch_id=? AND status=?",
                    ("cancelled", "cancelled", _now(), dispatch_id, _STATUS_QUEUED),
                )
                if updated.rowcount != 1:
                    refreshed = conn.execute(
                        "SELECT * FROM cursor_sdk_dispatches WHERE dispatch_id=?",
                        (dispatch_id,),
                    ).fetchone()
                    assert refreshed is not None
                    if refreshed["status"] in _STATUS_TERMINAL:
                        return CancelDispatchResult(
                            outcome="already_terminal",
                            row=_row_to_dict(refreshed),
                        )
                    raise NotCancellableRunning(
                        dispatch_id=dispatch_id,
                        status=str(refreshed["status"]),
                        thread_id=refreshed["thread_id"],
                    )
                if patch:
                    _merge_record_json_conn(conn, dispatch_id=dispatch_id, patch=patch)
                refreshed = conn.execute(
                    "SELECT * FROM cursor_sdk_dispatches WHERE dispatch_id=?",
                    (dispatch_id,),
                ).fetchone()
                assert refreshed is not None
                return CancelDispatchResult(
                    outcome="cancelled",
                    row=_row_to_dict(refreshed),
                )
            raise NotCancellableRunning(
                dispatch_id=dispatch_id,
                status=status,
                thread_id=row["thread_id"],
            )

    def mark_terminal(
        self,
        *,
        dispatch_id: str,
        terminal_status: str,
        only_from_statuses: tuple[str, ...] | None = None,
        registry_work_status: str | None = None,
    ) -> str | None:
        """Mark terminal; return ``lease_key`` when present for FIFO promotion.

        Callers must emit a foldable ``frontier.sdk.worker.*`` terminal (or route
        through ``_mark_terminal_and_promote`` which synthesizes unclassified) before
        ``lease.released`` — this method does not emit worker lifecycle events.

        ``only_from_statuses`` opts into a guarded mark: see
        :meth:`mark_terminal_checked`. Callers that need to know whether the mark
        landed must call that method, since a ``None`` return here is
        indistinguishable from a row that simply holds no lease.
        """
        return self.mark_terminal_checked(
            dispatch_id=dispatch_id,
            terminal_status=terminal_status,
            only_from_statuses=only_from_statuses,
            registry_work_status=registry_work_status,
        ).lease_key

    def mark_terminal_checked(
        self,
        *,
        dispatch_id: str,
        terminal_status: str,
        only_from_statuses: tuple[str, ...] | None = None,
        registry_work_status: str | None = None,
    ) -> TerminalMarkResult:
        """Mark terminal, reporting whether the mark landed.

        Default (``only_from_statuses=None``) is unguarded and flips the row from
        any status, which is what the long-standing callers want: they have
        already decided the dispatch is over.

        Pass ``only_from_statuses`` when a concurrent writer may legitimately
        close the row first — an operator cancel, an await-reply seal, or a reap.
        The status predicate then rides in the ``UPDATE`` itself under
        ``BEGIN IMMEDIATE``, so a writer committing between the status read and
        the mark cannot be overwritten. When the predicate does not match,
        ``marked`` is ``False`` and **no** side effect runs: no status flip, no
        ``memo_state``, no ``cursor_dispatch_stop_service`` row, no registry
        work_status stamp.
        """
        assert terminal_status in _STATUS_TERMINAL
        lease_key: str | None = None
        marked = True
        with self._connect() as conn:
            if only_from_statuses is not None:
                conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT lease_key, source_repo, wake_lane, thread_id, record_json, "
                "caller_agent, memo_state FROM cursor_sdk_dispatches WHERE dispatch_id=?",
                (dispatch_id,),
            ).fetchone()
            if row is not None:
                lease_key = _resolve_lease_key(
                    lease_key=row["lease_key"], source_repo=row["source_repo"]
                )
            owe_memo = False
            if row is not None and row["memo_state"] is None:
                from services.git_integration_worker.cursor_sdk_closeout.closeout_memo_emit import (
                    memo_owe_on_terminal,
                )

                try:
                    rec = json.loads(row["record_json"] or "{}")
                except json.JSONDecodeError:
                    rec = {}
                if not isinstance(rec, dict):
                    rec = {}
                row_dict = {key: row[key] for key in row.keys()}
                owe_memo = memo_owe_on_terminal(row_dict, rec)
            next_at = time.time() + 30 if owe_memo else None
            guard = ""
            params: list[Any] = [
                terminal_status,
                terminal_status,
                _now(),
                1 if owe_memo else 0,
                1 if owe_memo else 0,
                next_at,
                dispatch_id,
            ]
            if only_from_statuses is not None:
                placeholders = ",".join("?" for _ in only_from_statuses)
                guard = f" AND status IN ({placeholders})"
                params.extend(only_from_statuses)
            cur = conn.execute(
                "UPDATE cursor_sdk_dispatches SET status=?, terminal_status=?, terminal_at=?, "
                "memo_state=CASE WHEN ? AND memo_state IS NULL "
                "THEN 'owed' ELSE memo_state END, "
                "memo_next_at=CASE WHEN ? AND memo_state IS NULL "
                "THEN ? ELSE memo_next_at END "
                f"WHERE dispatch_id=?{guard}",
                params,
            )
            if only_from_statuses is not None and cur.rowcount == 0:
                conn.commit()
                return TerminalMarkResult(marked=False, lease_key=None)
            conn.execute(
                "INSERT OR IGNORE INTO cursor_dispatch_stop_service "
                "(stop_id, serviced_admit) VALUES (?, NULL)",
                (dispatch_id,),
            )
            conn.commit()
        from services.git_integration_worker.cursor_sdk_work_registry_admit import (
            stamp_registry_terminal_work_status,
        )

        stamp_registry_terminal_work_status(
            dispatch_id=dispatch_id,
            terminal_status=terminal_status,
            ledger=self,
            work_status_override=registry_work_status,
        )
        return TerminalMarkResult(marked=marked, lease_key=lease_key)

    def _inherit_resume_wake_lane(self, req: CursorDispatchRequest) -> None:
        """Copy ``wake_lane`` from a ``resume_of`` parent. ``nest_under`` does not."""
        if req.wake_lane or req.nest_under or not req.resume_of:
            return
        try:
            with self._connect() as conn:
                row = conn.execute(
                    "SELECT wake_lane FROM cursor_sdk_dispatches WHERE dispatch_id=?",
                    (req.resume_of,),
                ).fetchone()
        except sqlite3.OperationalError:
            return
        if row is None or "wake_lane" not in row.keys():
            return
        inherited = row["wake_lane"]
        if inherited:
            req.wake_lane = str(inherited)

    def claim_memo(self, dispatch_id: str) -> int | None:
        """One winner for an owed memo. Returns claim generation token or None."""
        from services.git_integration_worker.cursor_sdk_closeout.closeout_memo_emit import (
            parent_bus_target,
        )

        now = time.time()
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT memo_state, wake_lane, record_json, caller_agent, thread_id, "
                "memo_next_at, memo_claim_gen FROM cursor_sdk_dispatches WHERE dispatch_id=?",
                (dispatch_id,),
            ).fetchone()
            if row is None:
                conn.commit()
                return None
            try:
                rec = json.loads(row["record_json"] or "{}")
            except json.JSONDecodeError:
                rec = {}
            if not isinstance(rec, dict):
                rec = {}
            row_dict = {key: row[key] for key in row.keys()}
            is_parent_bus = parent_bus_target(row_dict, rec) is not None
            lease_until = (now + 300) if is_parent_bus else None
            state = str(row_dict.get("memo_state") or "")
            claim_gen: int | None = None
            if state == "owed":
                cur = conn.execute(
                    "UPDATE cursor_sdk_dispatches SET memo_state='claimed', "
                    "memo_next_at=?, memo_claim_gen=memo_claim_gen+1 "
                    "WHERE dispatch_id=? AND memo_state='owed'",
                    (lease_until, dispatch_id),
                )
                if cur.rowcount == 1:
                    gen_row = conn.execute(
                        "SELECT memo_claim_gen FROM cursor_sdk_dispatches "
                        "WHERE dispatch_id=?",
                        (dispatch_id,),
                    ).fetchone()
                    claim_gen = int(gen_row["memo_claim_gen"]) if gen_row else None
            elif (
                is_parent_bus
                and state == "claimed"
                and row_dict.get("memo_next_at") is not None
                and float(row_dict["memo_next_at"]) <= now
            ):
                cur = conn.execute(
                    "UPDATE cursor_sdk_dispatches SET memo_next_at=?, "
                    "memo_claim_gen=memo_claim_gen+1 "
                    "WHERE dispatch_id=? AND memo_state='claimed' "
                    "AND memo_next_at IS NOT NULL AND memo_next_at<=?",
                    (now + 300, dispatch_id, now),
                )
                if cur.rowcount == 1:
                    gen_row = conn.execute(
                        "SELECT memo_claim_gen FROM cursor_sdk_dispatches "
                        "WHERE dispatch_id=?",
                        (dispatch_id,),
                    ).fetchone()
                    claim_gen = int(gen_row["memo_claim_gen"]) if gen_row else None
            conn.commit()
            return claim_gen

    def finish_memo(
        self,
        dispatch_id: str,
        *,
        state: str,
        next_at: float | None = None,
        attempts: int | None = None,
        claim_gen: int | None = None,
    ) -> None:
        """Write memo state. ``claim_gen`` fences post-claim updates to one attempt."""
        with self._connect() as conn:
            if claim_gen is None:
                conn.execute(
                    "UPDATE cursor_sdk_dispatches SET memo_state=?, "
                    "memo_next_at=COALESCE(?, memo_next_at), "
                    "memo_attempts=COALESCE(?, memo_attempts) "
                    "WHERE dispatch_id=? AND memo_state='owed'",
                    (state, next_at, attempts, dispatch_id),
                )
            else:
                conn.execute(
                    "UPDATE cursor_sdk_dispatches SET memo_state=?, "
                    "memo_next_at=COALESCE(?, memo_next_at), "
                    "memo_attempts=COALESCE(?, memo_attempts) "
                    "WHERE dispatch_id=? AND memo_state='claimed' "
                    "AND memo_claim_gen=?",
                    (state, next_at, attempts, dispatch_id, claim_gen),
                )

    def memo_row(self, dispatch_id: str) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM cursor_sdk_dispatches WHERE dispatch_id=?",
                (dispatch_id,),
            ).fetchone()
        if row is None:
            return None
        return {key: row[key] for key in row.keys()}

    def list_owed_memos(self, *, now: float) -> list[str]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT dispatch_id FROM cursor_sdk_dispatches "
                "WHERE memo_next_at IS NOT NULL AND memo_next_at<=? AND ("
                "memo_state='owed' OR memo_state='claimed')",
                (now,),
            ).fetchall()
        return [str(row["dispatch_id"]) for row in rows]

    def claim_stop_service(self, stop_id: str, admit_dispatch_id: str) -> bool:
        """Claim the single admit slot for a terminal stop row.

        Succeeds only when ``serviced_admit`` is still null. A lost race or a
        repeat attempt after a prior claim returns False (cap is 1).
        """
        sid = str(stop_id or "").strip()
        admit = str(admit_dispatch_id or "").strip()
        if not sid or not admit:
            return False
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            cur = conn.execute(
                "UPDATE cursor_dispatch_stop_service "
                "SET serviced_admit = ? "
                "WHERE stop_id = ? AND serviced_admit IS NULL",
                (admit, sid),
            )
            claimed = cur.rowcount == 1
            conn.commit()
            return claimed

    def release_stop_service(self, stop_id: str, admit_dispatch_id: str) -> bool:
        """Give the admit slot back when the claimed admit was refused upstream.

        Only the holder of ``admit_dispatch_id`` can release; a slot already
        rebound to another admit is left alone. Without this, one refused POST
        pins the slot to an id that never becomes a row and every later retry
        fails ``claim_stop_service``.
        """
        sid = str(stop_id or "").strip()
        admit = str(admit_dispatch_id or "").strip()
        if not sid or not admit:
            return False
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            cur = conn.execute(
                "UPDATE cursor_dispatch_stop_service "
                "SET serviced_admit = NULL "
                "WHERE stop_id = ? AND serviced_admit = ?",
                (sid, admit),
            )
            released = cur.rowcount == 1
            conn.commit()
            return released

    def unstarted_claims(self) -> list[dict[str, str]]:
        """Stop rows with a won admit claim but no matching dispatch row yet."""
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT s.stop_id, s.serviced_admit "
                "FROM cursor_dispatch_stop_service s "
                "WHERE s.serviced_admit IS NOT NULL "
                "AND NOT EXISTS ("
                "  SELECT 1 FROM cursor_sdk_dispatches d "
                "  WHERE d.dispatch_id = s.serviced_admit"
                ")"
            ).fetchall()
        return [
            {
                "stop_id": str(row["stop_id"]),
                "serviced_admit": str(row["serviced_admit"]),
            }
            for row in rows
        ]

    def promote_next_queued(
        self,
        *,
        lease_key: str | None = None,
        source_repo: str | None = None,
        worker_instance: str | None = None,
    ) -> PromotedDispatch | None:
        """Advance the FIFO head ``queued`` row to ``admitted`` when lease is free.

        Queued rows from a prior worker restart remain in the durable ledger;
        promotion is lease-global (not scoped to ``worker_instance``) and
        re-homes the head row onto the live worker.
        """
        key = _resolve_lease_key(lease_key=lease_key, source_repo=source_repo)
        if not key:
            return None
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            parked = conn.execute(
                "SELECT dispatch_id FROM cursor_sdk_dispatches "
                "WHERE lease_key=? AND COALESCE(read_only,0)=0 "
                "AND status=? LIMIT 1",
                (key, _STATUS_PARKED_WAITING),
            ).fetchone()
            if parked is not None:
                return None
            active = conn.execute(
                "SELECT dispatch_id FROM cursor_sdk_dispatches "
                "WHERE lease_key=? AND COALESCE(read_only,0)=0 "
                "AND status IN ('admitted','running') LIMIT 1",
                (key,),
            ).fetchone()
            if active is not None:
                return None
            head = conn.execute(
                "SELECT dispatch_id, thread_id, execution_id, caller_agent, "
                "resolved_model, source_repo, lease_key, contract, read_only, record_json "
                "FROM cursor_sdk_dispatches "
                "WHERE lease_key=? AND COALESCE(read_only,0)=0 AND status='queued' "
                "ORDER BY rowid ASC LIMIT 1",
                (key,),
            ).fetchone()
            if head is None:
                return None
            updated = conn.execute(
                "UPDATE cursor_sdk_dispatches SET status=?, queued_at=NULL, "
                "worker_instance=? "
                "WHERE dispatch_id=? AND status='queued'",
                (_STATUS_ADMITTED, worker_instance, head["dispatch_id"]),
            )
            if updated.rowcount != 1:
                return None
        return PromotedDispatch(
            dispatch_id=head["dispatch_id"],
            thread_id=head["thread_id"],
            execution_id=head["execution_id"],
            caller_agent=head["caller_agent"],
            resolved_model=head["resolved_model"],
            source_repo=head["source_repo"],
            lease_key=head["lease_key"],
            contract=head["contract"],
            read_only=bool(head["read_only"]),
            record_json=head["record_json"] or "{}",
        )

    def demote_admitted_to_queued(self, *, dispatch_id: str) -> bool:
        """Restore a promoted-but-not-started row to FIFO queue during drain."""
        with self._connect() as conn:
            updated = conn.execute(
                "UPDATE cursor_sdk_dispatches SET status=?, queued_at=COALESCE(queued_at, ?) "
                "WHERE dispatch_id=? AND status=?",
                (_STATUS_QUEUED, _now(), dispatch_id, _STATUS_ADMITTED),
            )
            return updated.rowcount == 1

    def stale_writers(
        self,
        *,
        threshold_s: float,
        dead_run_grace_s: float,
        worker_instance: str | None,
        arming_timeout_s: float | None = None,
    ) -> list[str]:
        """Orphan scan via ``blocking_holders − live_holders`` (5960 L1).

        Heartbeat staleness downgrades an otherwise task-live admitted/running
        holder to orphan so wedged coroutines remain reclaimable.
        """
        from services.git_integration_worker.cursor_sdk_park import orphan_holders

        return orphan_holders(
            self,
            threshold_s=threshold_s,
            dead_run_grace_s=dead_run_grace_s,
            worker_instance=worker_instance,
            arming_timeout_s=arming_timeout_s,
        )

    def orphan_holders(
        self,
        *,
        threshold_s: float | None = None,
        dead_run_grace_s: float | None = None,
        worker_instance: str | None = None,
        arming_timeout_s: float | None = None,
    ) -> list[str]:
        from services.git_integration_worker.cursor_sdk_park import orphan_holders

        return orphan_holders(
            self,
            threshold_s=threshold_s,
            dead_run_grace_s=dead_run_grace_s,
            worker_instance=worker_instance,
            arming_timeout_s=arming_timeout_s,
        )

    def release_stale_writer(
        self, *, dispatch_id: str, force: bool = False
    ) -> str | None:
        """Conservatively fail a stale lease holder; return ``lease_key``.

        A live registered task normally vetoes the release. ``force`` overrides
        that veto for a deliberate sweeper reap: a wedged coroutine keeps its
        task live indefinitely, so honouring the veto would leave the row
        ``running`` after the capacity slot has already been force-released —
        split-brain, and the exact reason the pre-arm wedge survived two drains.
        """
        with self._connect() as conn:
            row = conn.execute(
                "SELECT lease_key, source_repo, status FROM cursor_sdk_dispatches "
                "WHERE dispatch_id=?",
                (dispatch_id,),
            ).fetchone()
            if row is None or row["status"] not in _ACTIVE_WRITER_STATUSES:
                return None
            if (
                not force
                and self._tasks.get(dispatch_id) is not None
                and not self._tasks[dispatch_id].done()
            ):
                return None
            conn.execute(
                "UPDATE cursor_sdk_dispatches SET status=?, terminal_status=?, terminal_at=? "
                "WHERE dispatch_id=? AND status IN ('admitted','running')",
                ("failed", "failed", _now(), dispatch_id),
            )
            return _resolve_lease_key(
                lease_key=row["lease_key"], source_repo=row["source_repo"]
            )

    def count_active_write_leases(
        self,
        *,
        lease_key: str | None = None,
        source_repo: str | None = None,
    ) -> int:
        """Live write-capable dispatches holding a lease for this checkout key."""
        key = _resolve_lease_key(lease_key=lease_key, source_repo=source_repo)
        with self._connect() as conn:
            return len(_fetch_write_lease_holders_conn(conn, lease_key=key))

    def overlapping_write_dispatches(
        self,
        *,
        lease_key: str | None = None,
        source_repo: str | None = None,
        admit_at: str,
        closeout_at: str,
        exclude_dispatch_id: str | None = None,
    ) -> list[dict[str, Any]]:
        """Peer write-capable dispatches whose interval overlapped [admit_at, closeout_at]."""
        key = _resolve_lease_key(lease_key=lease_key, source_repo=source_repo)
        if not key:
            return []
        sql = (
            "SELECT dispatch_id, started_at, terminal_at "
            "FROM cursor_sdk_dispatches "
            "WHERE lease_key=? AND COALESCE(read_only,0)=0 "
            "AND started_at IS NOT NULL "
            "AND started_at <= ? AND (terminal_at IS NULL OR terminal_at >= ?)"
        )
        params: list[Any] = [key, closeout_at, admit_at]
        if exclude_dispatch_id is not None:
            sql += " AND dispatch_id != ?"
            params.append(exclude_dispatch_id)
        with self._connect() as conn:
            rows = conn.execute(sql, params).fetchall()
        return [
            {
                "dispatch_id": row["dispatch_id"],
                "started_at": row["started_at"],
                "terminal_at": row["terminal_at"],
            }
            for row in rows
        ]

    def sole_non_terminal_display_holder(self) -> dict[str, Any] | None:
        """When exactly one non-terminal row exists, project it for busy_status display.

        An exited nest parent (``parked_waiting`` plus ``nest_parent_run_exited``)
        is not a live holder. Its run is over; the resume admit is the next
        writer. Counting that row makes ``busy_status`` defer restarts on a
        dispatch that is no longer working.
        """
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT dispatch_id, thread_id, resolved_model, status, record_json "
                "FROM cursor_sdk_dispatches "
                f"WHERE status IN ({_ACTIVE_IDENTITY_STATUSES}) "
                "AND NOT ("
                "status='parked_waiting' AND COALESCE("
                "json_extract(record_json, '$.nest_parent_run_exited'), 0) = 1"
                ") "
                "ORDER BY rowid ASC LIMIT 2"
            ).fetchall()
        if len(rows) != 1:
            return None
        row = rows[0]
        record_json = row["record_json"] if "record_json" in row.keys() else "{}"
        preview = _subject_preview(record_json or "{}")
        lane_val: str | None = None
        try:
            data = json.loads(record_json) if record_json else {}
            if isinstance(data, dict):
                raw_lane = data.get("lane")
                if isinstance(raw_lane, str) and raw_lane.strip():
                    lane_val = raw_lane.strip()
        except json.JSONDecodeError:
            lane_val = None
        holder: dict[str, Any] = {
            "dispatch_id": row["dispatch_id"],
            "thread_id": row["thread_id"],
            "model": row["resolved_model"],
            "subject_preview": preview,
            "status": row["status"],
        }
        if lane_val:
            holder["lane"] = lane_val
        return holder

    def lease_snapshot(
        self,
        *,
        lease_key: str | None = None,
        source_repo: str | None = None,
    ) -> dict[str, Any]:
        """Active write-lease holder, queued depth, and attributed queued writers."""
        key = _resolve_lease_key(lease_key=lease_key, source_repo=source_repo)
        with self._connect() as conn:
            if key:
                holder = _fetch_write_lease_holder_conn(conn, lease_key=key)
                queued = conn.execute(
                    "SELECT COUNT(*) AS n FROM cursor_sdk_dispatches "
                    "WHERE lease_key=? AND COALESCE(read_only,0)=0 AND status='queued'",
                    (key,),
                ).fetchone()
                queued_rows = conn.execute(
                    "SELECT dispatch_id, thread_id, lease_key "
                    "FROM cursor_sdk_dispatches "
                    "WHERE lease_key=? AND COALESCE(read_only,0)=0 AND status='queued' "
                    "ORDER BY rowid ASC",
                    (key,),
                ).fetchall()
            else:
                holder = _fetch_write_lease_holder_conn(conn)
                queued = conn.execute(
                    "SELECT COUNT(*) AS n FROM cursor_sdk_dispatches "
                    "WHERE COALESCE(read_only,0)=0 AND status='queued'"
                ).fetchone()
                queued_rows = conn.execute(
                    "SELECT dispatch_id, thread_id, lease_key "
                    "FROM cursor_sdk_dispatches "
                    "WHERE COALESCE(read_only,0)=0 AND status='queued' "
                    "ORDER BY rowid ASC"
                ).fetchall()
            active_holders = _fetch_active_holders_conn(conn)
            non_terminal_conductor_count = _count_non_terminal_conductors_conn(conn)
        projection = _holder_projection(holder)
        queued_list: list[dict[str, Any]] = []
        for position, row in enumerate(queued_rows, start=1):
            row_key = _resolve_lease_key(
                lease_key=row["lease_key"], source_repo=source_repo
            )
            resolved_key = row_key or key or ""
            queued_list.append(
                {
                    "dispatch_id": row["dispatch_id"],
                    "thread_id": row["thread_id"],
                    "queue_position": position,
                    "lease_key": resolved_key,
                    "queued_on": f"write_lease:{resolved_key}",
                }
            )
        return {
            **projection,
            "active_holders": active_holders,
            "non_terminal_conductor_count": non_terminal_conductor_count,
            "holder_source_repo": (
                holder["source_repo"] if holder is not None else source_repo
            ),
            "queue_depth": int(queued["n"]) if queued else 0,
            "queued": queued_list,
        }

    def dispatch_status_by_thread(self, *, thread_id: str) -> dict[str, Any] | None:
        """Latest cursor_sdk_dispatches row for a thread → status projection, or None."""
        with self._connect() as conn:
            row = conn.execute(
                "SELECT dispatch_id, status, execution_id, started_at, "
                "last_heartbeat_at, COALESCE(read_only,0) AS read_only, queued_at "
                "FROM cursor_sdk_dispatches WHERE thread_id=? "
                "ORDER BY COALESCE(started_at, queued_at) DESC, rowid DESC LIMIT 1",
                (thread_id,),
            ).fetchone()
        if row is None:
            return None
        return {
            "dispatch_id": row["dispatch_id"],
            "status": row["status"],
            "execution_id": row["execution_id"],
            "started_at": row["started_at"],
            "last_heartbeat_at": row["last_heartbeat_at"],
            "read_only": bool(row["read_only"]),
            "queued_at": row["queued_at"],
        }

    def dispatch_status_by_id(self, *, dispatch_id: str) -> dict[str, Any] | None:
        """Status projection for one dispatch row, or None when unknown.

        The by-thread variant returns only the newest row, so a poller waiting on
        a specific dispatch can miss its terminal entirely once a sibling admits
        on the same thread. Pollers that know their id should use this instead.
        """
        with self._connect() as conn:
            row = conn.execute(
                "SELECT dispatch_id, status, execution_id, started_at, "
                "last_heartbeat_at, COALESCE(read_only,0) AS read_only, queued_at "
                "FROM cursor_sdk_dispatches WHERE dispatch_id=?",
                (dispatch_id,),
            ).fetchone()
        if row is None:
            return None
        return {
            "dispatch_id": row["dispatch_id"],
            "status": row["status"],
            "execution_id": row["execution_id"],
            "started_at": row["started_at"],
            "last_heartbeat_at": row["last_heartbeat_at"],
            "read_only": bool(row["read_only"]),
            "queued_at": row["queued_at"],
        }

    def startup_reconcile(self, *, worker_instance: str) -> list[str]:
        """Return lease keys needing promotion after orphan scan at boot."""
        del worker_instance
        lease_keys: set[str] = set()
        for dispatch_id in self.orphan_holders():
            with self._connect() as conn:
                row = conn.execute(
                    "SELECT lease_key, source_repo, status, park_child_dispatch_id "
                    "FROM cursor_sdk_dispatches WHERE dispatch_id=?",
                    (dispatch_id,),
                ).fetchone()
            if row is None:
                continue
            key = _resolve_lease_key(
                lease_key=row["lease_key"], source_repo=row["source_repo"]
            )
            if row["status"] in _ACTIVE_WRITER_STATUSES:
                self.mark_terminal(dispatch_id=dispatch_id, terminal_status="failed")
            elif row["status"] == _STATUS_PARKED_WAITING:
                child_id = row["park_child_dispatch_id"]
                if child_id:
                    with self._connect() as conn:
                        child = conn.execute(
                            "SELECT status FROM cursor_sdk_dispatches WHERE dispatch_id=?",
                            (child_id,),
                        ).fetchone()
                    if (
                        child is not None
                        and child["status"] not in _STATUS_TERMINAL
                        and child["status"] != "claimed"
                    ):
                        self.mark_terminal(
                            dispatch_id=child_id, terminal_status="failed"
                        )
                self.restore_from_park(parent_id=dispatch_id)
                with self._connect() as conn:
                    after = conn.execute(
                        "SELECT status FROM cursor_sdk_dispatches WHERE dispatch_id=?",
                        (dispatch_id,),
                    ).fetchone()
                if after is not None and after["status"] == _STATUS_PARKED_WAITING:
                    continue
            if key:
                lease_keys.add(key)
        with self._connect() as conn:
            stale_park_rows = conn.execute(
                "SELECT dispatch_id, park_child_dispatch_id FROM cursor_sdk_dispatches "
                "WHERE status IN ('completed','failed','cancelled') "
                "AND park_child_dispatch_id IS NOT NULL"
            ).fetchall()
        for stale in stale_park_rows:
            parent_id = stale["dispatch_id"]
            child_id = stale["park_child_dispatch_id"]
            if not child_id:
                continue
            with self._connect() as conn:
                child = conn.execute(
                    "SELECT status FROM cursor_sdk_dispatches WHERE dispatch_id=?",
                    (child_id,),
                ).fetchone()
            if (
                child is not None
                and child["status"] not in _STATUS_TERMINAL
                and child["status"] != "claimed"
            ):
                self.mark_terminal(dispatch_id=child_id, terminal_status="failed")
            self.clear_park_child(parent_id=parent_id)
        with self._connect() as conn:
            for row in conn.execute(
                "SELECT DISTINCT lease_key, source_repo FROM cursor_sdk_dispatches "
                "WHERE status='queued' AND COALESCE(read_only,0)=0 "
                "AND (lease_key IS NOT NULL OR source_repo IS NOT NULL)"
            ):
                key = _resolve_lease_key(
                    lease_key=row["lease_key"], source_repo=row["source_repo"]
                )
                if key:
                    lease_keys.add(key)
        return sorted(lease_keys)

    def load_promoted_request(
        self, promoted: PromotedDispatch
    ) -> CursorDispatchRequest:
        data = json.loads(promoted.record_json)
        return CursorDispatchRequest(
            thread_id=promoted.thread_id,
            model=str(data.get("model") or promoted.resolved_model),
            dispatch_id=promoted.dispatch_id,
            execution_id=promoted.execution_id or promoted.dispatch_id,
            request_id=data.get("request_id"),
            caller_agent=promoted.caller_agent,
            packet_path=data.get("packet_path"),
            message=data.get("message"),
            handoff_contract=data.get("handoff_contract") or promoted.contract,
            prompt_preamble=data.get("prompt_preamble"),
            skills=data.get("skills"),
            model_knobs=data.get("model_knobs"),
            read_only=self.read_read_only(dispatch_id=promoted.dispatch_id),
            lane=data.get("lane"),
            worktree_isolated=bool(data.get("worktree_isolated", False)),
            worktree_path=data.get("worktree_path"),
            admitted_via=data.get("admitted_via"),
            workspace=data.get("workspace"),
        )

    def running_orphans(self) -> list[LedgerRow]:
        """status='running' rows with NO live local task (restart survivors)."""
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT dispatch_id, thread_id, execution_id, caller_agent, resolved_model, "
                "state_root, sdk_agent_id, sdk_run_id, status, started_at, last_heartbeat_at "
                "FROM cursor_sdk_dispatches WHERE status='running'"
            ).fetchall()
        out: list[LedgerRow] = []
        for r in rows:
            if (
                self._tasks.get(r["dispatch_id"]) is not None
                and not self._tasks[r["dispatch_id"]].done()
            ):
                continue
            out.append(LedgerRow(**{k: r[k] for k in r.keys()}))
        return out

    def register_task(self, dispatch_id: str, task: asyncio.Task[Any]) -> None:
        self._tasks[dispatch_id] = task

    def active_snapshot(self) -> dict[str, Any]:
        """Live-task-aware occupancy for the integrate restart-defer gate.

        Mirrors the deleted registry: a 'running' DB row with no live local
        task is an orphan (restart survivor) and is excluded so a crashed
        dispatch cannot wedge the gate. Use ``running_orphans`` for the
        reconciler view of survivors.
        """
        live = [op["op_id"] for op in self.live_dispatch_projections()]
        from services.git_integration_worker.cursor_sdk_orphan import (
            active_bridge_dispatch_ids,
        )

        bridge_ids = active_bridge_dispatch_ids()
        return {
            "running": len(live),
            "dispatch_ids": live,
            "active_bridges": len(bridge_ids),
            "active_bridge_dispatch_ids": bridge_ids,
        }

    def occupied_admit_lanes(self) -> set[str]:
        """Cursor lanes with an admitted or running row, the drain's wait set.

        Queued rows are excluded so a fenced admit does not count itself as
        the occupant. Read-only; no events. Empty when nothing is started.
        """
        from services.git_integration_worker.cursor_sdk_capacity_invariant import (
            resolve_admit_lane,
        )

        with self._connect() as conn:
            rows = conn.execute(
                "SELECT record_json, lease_key, source_repo FROM cursor_sdk_dispatches "
                "WHERE status IN ('admitted','running')"
            ).fetchall()
        return {
            resolve_admit_lane(
                record_json=row["record_json"],
                lease_key=row["lease_key"],
                source_repo=row["source_repo"],
            )
            for row in rows
        }

    def queued_writer_lease_keys(self) -> list[str]:
        """Lease keys that still have a queued write admit.

        A pending-intent fence queues onto a free lease. The boot reconcile
        is the only other scan, so a cancel that does not restart the worker
        never sees those rows. Held leases are included; promotion refuses
        them and leaves the FIFO wait in place.
        """
        keys: list[str] = []
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT DISTINCT lease_key, source_repo FROM cursor_sdk_dispatches "
                "WHERE status='queued' AND COALESCE(read_only,0)=0 "
                "AND (lease_key IS NOT NULL OR source_repo IS NOT NULL)"
            ).fetchall()
        for row in rows:
            key = _resolve_lease_key(
                lease_key=row["lease_key"], source_repo=row["source_repo"]
            )
            if key:
                keys.append(key)
        return sorted(set(keys))

    def live_dispatch_projections(self) -> list[dict[str, Any]]:
        """Human-readable live cursor-sdk ops for busy / active-work probes.

        Same live-task filter as ``active_snapshot`` (orphans excluded), but
        projects subject/model/thread so operators are not stuck with opaque
        dispatch UUIDs when diagnosing a busy git-worker.
        """
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT dispatch_id, thread_id, resolved_model, status, started_at, "
                "last_heartbeat_at, record_json, packet_path, work_key, source_ref, "
                "contract "
                "FROM cursor_sdk_dispatches WHERE status='running'"
            ).fetchall()
        out: list[dict[str, Any]] = []
        for row in rows:
            dispatch_id = row["dispatch_id"]
            task = self._tasks.get(dispatch_id)
            if task is None or task.done():
                continue
            holder = _holder_projection(row)
            out.append(
                {
                    "kind": "cursor_sdk",
                    "op_id": dispatch_id,
                    "route": "/api/v1/cursor/dispatch",
                    "admitted_at": holder.get("holder_started_at"),
                    "state": str(row["status"] or "running"),
                    "status": str(row["status"] or "running"),
                    "resolved_model": holder.get("holder_resolved_model"),
                    "subject_preview": holder.get("holder_subject_preview"),
                    "thread_id": holder.get("holder_thread_id"),
                    "started_at": holder.get("holder_started_at"),
                    "last_heartbeat_at": row["last_heartbeat_at"],
                    "work_key": holder.get("work_key"),
                    "source_ref": holder.get("source_ref"),
                    "contract": holder.get("contract"),
                }
            )
        return out

    def interval_rows_in_window(
        self,
        *,
        window_start: str | None = None,
        window_end: str | None = None,
    ) -> list[dict[str, Any]]:
        """Dispatch rows with both interval endpoints — read-only overlap census input."""
        sql = (
            "SELECT dispatch_id, contract, COALESCE(read_only, 0) AS read_only, "
            "started_at, terminal_at, last_heartbeat_at, record_json, lease_key, source_repo "
            "FROM cursor_sdk_dispatches "
            "WHERE started_at IS NOT NULL AND terminal_at IS NOT NULL"
        )
        params: list[Any] = []
        if window_start is not None:
            sql += " AND terminal_at >= ?"
            params.append(window_start)
        if window_end is not None:
            sql += " AND started_at <= ?"
            params.append(window_end)
        with self._connect() as conn:
            rows = conn.execute(sql, params).fetchall()
        return [dict(row) for row in rows]

    def upsert_api_role_completed_dispatch(
        self,
        *,
        execution_id: str,
        work_key: str,
        resolved_model: str,
        contract: str | None,
        record_json: str,
        stamp: str,
        terminal_status: str = "completed",
    ) -> str:
        """Insert or update a synthetic completed ledger row for API-role team_dispatch.

        Returns the ``dispatch_id`` that actually carries the completion: the
        admitted row when one was closed in place, else the synthetic ``api-`` row.
        Callers must project economics onto the returned id, not onto ``api-`` by
        construction, or a closed-in-place completion is credited to a row that
        does not exist (friction:41315 F7).

        Closing the admitted row in place merges the completion fields under
        ``BEGIN IMMEDIATE`` and then marks it terminal through
        :meth:`mark_terminal_checked` with ``only_from_statuses``, so a cancel,
        await-reply seal or reap that commits first keeps its own terminal status
        and the completion becomes a no-op flip. The economics merge still lands:
        usage belongs to the row whether or not the status flip won.

        Side effects that fire on the winning flip: memo owe, the
        ``cursor_dispatch_stop_service`` row, and the registry work_status stamp.
        Lease FIFO promotion does not, and does not need to — API-role rows carry
        no lease. Their admit site
        (``universal-stargate/systems/frontier_consult/api_role_generate.py``)
        passes neither ``lease_key`` nor ``source_repo``, and the synthetic insert
        below names neither column, so :func:`_resolve_lease_key` resolves ``None``
        for every row this method touches (friction:41315 M1, branch a).
        """
        dispatch_id = f"api-{execution_id}"
        try:
            patch = json.loads(record_json or "{}")
        except json.JSONDecodeError:
            patch = {}
        if not isinstance(patch, dict):
            patch = {}
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            open_row = conn.execute(
                "SELECT dispatch_id FROM cursor_sdk_dispatches "
                "WHERE (dispatch_id=? OR execution_id=?) "
                f"AND status IN ({_API_ROLE_CLOSEABLE_STATUSES}) "
                "ORDER BY (dispatch_id=?) DESC, rowid DESC LIMIT 1",
                (execution_id, execution_id, execution_id),
            ).fetchone()
            if open_row is not None:
                admitted_id = str(open_row["dispatch_id"])
                conn.execute(
                    "UPDATE cursor_sdk_dispatches SET "
                    "execution_id=COALESCE(execution_id, ?), resolved_model=?, "
                    "contract=COALESCE(contract, ?), work_key=COALESCE(work_key, ?), "
                    "started_at=COALESCE(started_at, ?) "
                    "WHERE dispatch_id=?",
                    (
                        execution_id,
                        resolved_model,
                        contract or "freeform",
                        work_key,
                        stamp,
                        admitted_id,
                    ),
                )
                _merge_record_json_conn(conn, dispatch_id=admitted_id, patch=patch)
                conn.commit()
                self.mark_terminal(
                    dispatch_id=admitted_id,
                    terminal_status=terminal_status,
                    only_from_statuses=_API_ROLE_ACTIVE_STATUSES,
                )
                return admitted_id
            settled = conn.execute(
                "SELECT dispatch_id FROM cursor_sdk_dispatches "
                "WHERE (dispatch_id IN (?, ?) OR execution_id=?) "
                f"AND status IN ({_TERMINAL_STATUS_CHECK}) "
                "ORDER BY (dispatch_id=?) DESC, rowid DESC LIMIT 1",
                (execution_id, dispatch_id, execution_id, execution_id),
            ).fetchone()
            if settled is not None:
                settled_id = str(settled["dispatch_id"])
                conn.execute(
                    "UPDATE cursor_sdk_dispatches SET terminal_at=COALESCE(terminal_at, ?), "
                    "resolved_model=?, "
                    "contract=COALESCE(contract, ?) WHERE dispatch_id=?",
                    (stamp, resolved_model, contract or "freeform", settled_id),
                )
                _merge_record_json_conn(conn, dispatch_id=settled_id, patch=patch)
                conn.commit()
                return settled_id
            existing = conn.execute(
                "SELECT dispatch_id FROM cursor_sdk_dispatches WHERE dispatch_id=?",
                (dispatch_id,),
            ).fetchone()
            if existing is None:
                row_status = (
                    terminal_status
                    if terminal_status in _STATUS_TERMINAL
                    else "completed"
                )
                conn.execute(
                    "INSERT INTO cursor_sdk_dispatches "
                    "(dispatch_id, fingerprint, thread_id, execution_id, resolved_model, "
                    "message_present, status, record_json, contract, work_key, queued_at, "
                    "started_at, terminal_at, terminal_status) "
                    "VALUES (?, ?, '', ?, ?, 0, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        dispatch_id,
                        dispatch_id,
                        execution_id,
                        resolved_model,
                        row_status,
                        record_json,
                        contract or "freeform",
                        work_key,
                        stamp,
                        stamp,
                        stamp,
                        row_status,
                    ),
                )
            else:
                conn.execute(
                    "UPDATE cursor_sdk_dispatches SET record_json=?, terminal_at=?, "
                    "resolved_model=?, contract=? WHERE dispatch_id=?",
                    (
                        record_json,
                        stamp,
                        resolved_model,
                        contract or "freeform",
                        dispatch_id,
                    ),
                )
            conn.commit()
        return dispatch_id
