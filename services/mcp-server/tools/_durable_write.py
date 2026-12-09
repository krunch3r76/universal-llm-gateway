"""Durable atomic writes with post-persist verification.

Implementation lives in ``durable_io.atomic`` — the serialised leaf every
cortex-notes writer funnels through (flock + temp+fsync+replace + CAS).
This module keeps the historical ``tools._durable_write`` import path.

Call-keyed write receipts (inc7 part 2): optional ``idempotency_key`` on
writes records ``(key → path, sandbox, written_sha256)`` in a sqlite store
under the cortex sandbox ``.write-idempotency/`` tree so retries replay without
rewriting and ``lookup_write_by_idempotency_key`` classifies a lost response.

A pending row keeps the caller's preview digest until its owner records the
post-image under the path lock, after persist and before those bytes replace
the file. A row is finalized as landed from that recorded post-image, or,
when none was recorded, only after the owner's flock is free and the current
file matches the preview. A live owner's row is not finalized or released by
another caller; that caller gets the in-flight refusal. Every write settles
other pending rows for that path while the path lock is still held.
"""

from __future__ import annotations

import errno
import fcntl
import hashlib
import os
import sqlite3
import threading
import time
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from durable_io.atomic import (
    PreImageMismatchError,
    RmwResult,
    SourceDigestMismatchError,
    WriteVerifyError,
    durable_copy_file,
    finalize_atomic_replace,
    lock_path_for,
    path_flock,
    retain_existing,
    temp_path_for,
    verify_persisted,
    write_verify_error_dict,
)
from durable_io.atomic import (
    durable_rmw_text as _atomic_rmw_text,
)
from durable_io.atomic import (
    durable_write_bytes as _atomic_write_bytes,
)

WRITE_IDEM_PLACEHOLDER_SHA = "__pending__"
_WRITE_IDEM_LOCK = threading.Lock()
_CLAIM_WAIT_S = 10.0
# Existing in-flight refusal (same code string as other idempotent claim paths).
_IN_FLIGHT_RESULT: dict[str, Any] = {
    "error": "idempotency_in_flight",
    "reason": "idempotency_in_flight",
    "status_code": 409,
}


class _OpenClaim:
    """The claim row this thread inserted and still has to finalize."""

    def __init__(
        self, *, key: str, created_at: str, sandbox: str, rel_path: str
    ) -> None:
        self.key = key
        self.created_at = created_at
        self.sandbox = sandbox
        self.rel_path = rel_path


class _LockResult:
    """Claim flock outcome: held fd, or a row that landed while waiting."""

    def __init__(self, fd: int | None, landed: sqlite3.Row | None) -> None:
        self.fd = fd
        self.landed = landed


_OPEN_CLAIM = threading.local()
_HELD_CLAIM_KEYS = threading.local()


class HouseRulesSizeRejectedError(Exception):
    """Raised when a house-rules post-edit image fails the hop byte gate.

    Callers inside ``path_flock`` turn this into a structured fs refusal without
    persisting bytes. Defined in ``tools._durable_write`` so both ``tools.file_editor``
    and ``tools.filesystem._write_authority`` can import it at module load without
    entering the ``tools.filesystem.__init__`` → ``_ops_text`` → ``file_editor`` cycle.
    """

    def __init__(self, rejection: dict[str, Any]) -> None:
        self.rejection = rejection
        super().__init__(str(rejection.get("error")))


def content_sha256_hex(content: bytes | str) -> str:
    data = content if isinstance(content, bytes) else content.encode("utf-8")
    return hashlib.sha256(data).hexdigest()


def _idem_now() -> str:
    return datetime.now(UTC).isoformat()


def _write_idempotency_db_path() -> Path:
    from tools.filesystem._paths import SANDBOX_ROOT

    root = SANDBOX_ROOT / ".write-idempotency"
    root.mkdir(parents=True, exist_ok=True)
    return root / "keys.db"


def _idem_connect() -> sqlite3.Connection:
    with _WRITE_IDEM_LOCK:
        conn = sqlite3.connect(str(_write_idempotency_db_path()), timeout=30.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS write_idempotency_keys (
                idempotency_key TEXT PRIMARY KEY,
                sandbox TEXT NOT NULL,
                rel_path TEXT NOT NULL,
                written_sha256 TEXT NOT NULL,
                content_sha256 TEXT NOT NULL,
                created_at TEXT NOT NULL
            )
            """
        )
        return conn


def _idem_row_landed(row: sqlite3.Row) -> bool:
    sha = str(row["written_sha256"])
    return bool(sha) and sha != WRITE_IDEM_PLACEHOLDER_SHA


def _idem_resolved_path(sandbox: str, rel_path: str) -> Path | None:
    rel = rel_path.lstrip("/")
    if sandbox == "cortex":
        from tools.filesystem._paths import SANDBOX_ROOT

        return (SANDBOX_ROOT / rel).resolve()
    if sandbox == "workspaces":
        root = Path(os.environ.get("PROJECT_ROOT", "/data/project")).resolve()
        return (root / rel).resolve()
    return None


def _file_content_sha256_at(sandbox: str, rel_path: str) -> str | None:
    resolved = _idem_resolved_path(sandbox, rel_path)
    if resolved is None or not resolved.is_file():
        return None
    return content_sha256_hex(resolved.read_bytes())


def _landed_receipt_from_row(row: sqlite3.Row) -> dict[str, Any]:
    written = str(row["written_sha256"])
    rel = str(row["rel_path"])
    sandbox = str(row["sandbox"])
    return {
        "path": rel,
        "sandbox": sandbox,
        "written_sha256": written,
        "data": {"written_sha256": written},
    }


def _row_created_at(row: sqlite3.Row) -> str | None:
    if "created_at" not in row.keys():
        return None
    return str(row["created_at"])


def _held_claim_keys() -> set[str]:
    keys = getattr(_HELD_CLAIM_KEYS, "keys", None)
    if keys is None:
        keys = set()
        _HELD_CLAIM_KEYS.keys = keys
    return keys


def _self_holds_claim_lock(key: str) -> bool:
    return key in _held_claim_keys()


def _open_claim_matches(key: str, created_at: str | None) -> bool:
    claim = getattr(_OPEN_CLAIM, "claim", None)
    if not isinstance(claim, _OpenClaim) or created_at is None:
        return False
    return claim.key == key and claim.created_at == created_at


def _unnoted_content(digest: str) -> str:
    """Hide a preview digest so a file match is not treated as a post-image."""
    if digest.startswith(WRITE_IDEM_PLACEHOLDER_SHA):
        return digest
    return WRITE_IDEM_PLACEHOLDER_SHA + digest


def _noted_post_image(stored: str) -> str | None:
    """Return the post-image digest the owner recorded, else None."""
    if len(stored) == 64 and all(c in "0123456789abcdef" for c in stored):
        return stored
    return None


def _preview_digest(stored: str) -> str | None:
    prefix = WRITE_IDEM_PLACEHOLDER_SHA
    if not stored.startswith(prefix) or stored == prefix:
        return None
    body = stored[len(prefix) :]
    return body or None


def _owner_is_dead(key: str, created_at: str | None) -> bool:
    """True when an un-noted row may be classified against the current file.

    The live owner still holds the flock. A caller that already acquired this
    key's flock did so because that owner is dead. Any other caller must
    observe the flock free before classifying.
    """
    if _open_claim_matches(key, created_at):
        return False
    if _self_holds_claim_lock(key):
        return True
    foreign = _try_claim_lock_nb(key)
    if foreign is None:
        return False
    _release_claim_lock(foreign)
    return True


def _is_in_flight(result: dict[str, Any] | None) -> bool:
    return isinstance(result, dict) and result.get("reason") == "idempotency_in_flight"


def _try_reconcile_pending_row(
    conn: sqlite3.Connection,
    *,
    idempotency_key: str,
    row: sqlite3.Row,
) -> dict[str, Any] | None:
    """Finalize from the recorded post-image, or after the owner's flock is free.

    A live owner's un-noted row is left untouched. The caller receives the
    existing in-flight refusal instead of a landed receipt.
    """
    if _idem_row_landed(row):
        return _landed_receipt_from_row(row)
    expected = str(row["content_sha256"])
    sandbox = str(row["sandbox"])
    rel = str(row["rel_path"])
    on_disk = _file_content_sha256_at(sandbox, rel)
    created_at = _row_created_at(row)
    noted = _noted_post_image(expected)

    def _finish(digest: str) -> dict[str, Any] | None:
        if on_disk is None or on_disk != digest:
            return None
        _finalize_write_idempotency_claim(
            conn,
            idempotency_key=idempotency_key,
            written_sha256=on_disk,
            created_at=created_at,
        )
        landed = conn.execute(
            "SELECT sandbox, rel_path, written_sha256, content_sha256, created_at "
            "FROM write_idempotency_keys WHERE idempotency_key = ? LIMIT 1",
            (idempotency_key,),
        ).fetchone()
        if landed is None or not _idem_row_landed(landed):
            return None
        return _landed_receipt_from_row(landed)

    if noted is not None:
        return _finish(noted)
    if not _owner_is_dead(idempotency_key, created_at):
        return dict(_IN_FLIGHT_RESULT)
    preview = _preview_digest(expected)
    if preview is None:
        return None
    return _finish(preview)


def lookup_write_by_idempotency_key(key: str) -> dict[str, Any] | None:
    """Classify-by-key read: landed receipt fields, or ``None`` when not landed."""
    with _idem_connect() as conn:
        row = conn.execute(
            "SELECT sandbox, rel_path, written_sha256, content_sha256, created_at "
            "FROM write_idempotency_keys WHERE idempotency_key = ? LIMIT 1",
            (key,),
        ).fetchone()
        if row is None:
            return None
        if _idem_row_landed(row):
            return _landed_receipt_from_row(row)
        reconciled = _try_reconcile_pending_row(conn, idempotency_key=key, row=row)
        if _is_in_flight(reconciled):
            return reconciled
        if reconciled is not None:
            conn.commit()
            return reconciled
        row = _wait_for_landed_row(idempotency_key=key, timeout_s=0.5)
        if row is not None:
            return _landed_receipt_from_row(row)
        with _idem_connect() as poll:
            row2 = poll.execute(
                "SELECT sandbox, rel_path, written_sha256, content_sha256, created_at "
                "FROM write_idempotency_keys WHERE idempotency_key = ? LIMIT 1",
                (key,),
            ).fetchone()
            if row2 is not None and not _idem_row_landed(row2):
                reconciled2 = _try_reconcile_pending_row(
                    poll, idempotency_key=key, row=row2
                )
                if _is_in_flight(reconciled2):
                    return reconciled2
                if reconciled2 is not None:
                    poll.commit()
                    return reconciled2
        return None


def _replay_dict_from_row(row: sqlite3.Row) -> dict[str, Any]:
    written = str(row["written_sha256"])
    return {
        "path": str(row["rel_path"]),
        "sandbox": str(row["sandbox"]),
        "written_sha256": written,
        "idempotent_replay": True,
    }


def _emit_replay(
    shaped: dict[str, Any],
    replay_result: Callable[[dict[str, Any]], dict[str, Any]] | None,
) -> dict[str, Any]:
    if replay_result is not None:
        return replay_result(dict(shaped))
    return dict(shaped)


def _claim_lock_file(key: str) -> Path:
    """Per-key flock file released by the kernel when the owner process dies."""
    directory = _write_idempotency_db_path().parent / "claims"
    directory.mkdir(parents=True, exist_ok=True)
    return directory / content_sha256_hex(key)


def _release_claim_lock(fd: int) -> None:
    try:
        fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


def _flock_busy(exc: OSError) -> bool:
    return isinstance(exc, BlockingIOError) or exc.errno in (
        errno.EAGAIN,
        errno.EWOULDBLOCK,
    )


def _try_claim_lock_nb(key: str) -> int | None:
    """Return an exclusive claim fd, or ``None`` when the owner is still alive."""
    fd = os.open(str(_claim_lock_file(key)), os.O_RDWR | os.O_CREAT, 0o644)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as exc:
        os.close(fd)
        if _flock_busy(exc):
            return None
        raise
    return fd


def _landed_row(key: str) -> sqlite3.Row | None:
    with _idem_connect() as conn:
        row = conn.execute(
            "SELECT sandbox, rel_path, written_sha256, content_sha256, created_at "
            "FROM write_idempotency_keys WHERE idempotency_key = ? LIMIT 1",
            (key,),
        ).fetchone()
    if row is None or not _idem_row_landed(row):
        return None
    return row


def _acquire_claim_lock(key: str, *, timeout_s: float) -> _LockResult:
    """Wait up to ``timeout_s`` for the owner's flock, or for the row to land.

    The fd is closed on every exit that does not hand it to the caller. The
    caller closes the fd it receives.
    """
    fd = os.open(str(_claim_lock_file(key)), os.O_RDWR | os.O_CREAT, 0o644)
    try:
        deadline = time.monotonic() + timeout_s
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError as exc:
                if not _flock_busy(exc):
                    raise
            else:
                owned = fd
                fd = -1
                return _LockResult(owned, None)
            landed = _landed_row(key)
            if landed is not None:
                return _LockResult(None, landed)
            if time.monotonic() >= deadline:
                return _LockResult(None, None)
            time.sleep(0.01)
    finally:
        if fd >= 0:
            os.close(fd)


def _path_matches_claim(dest: Path, sandbox: str, rel_path: str) -> bool:
    rel = rel_path.lstrip("/")
    try:
        dest_resolved = dest.resolve()
    except OSError:
        dest_resolved = dest
    resolved = _idem_resolved_path(sandbox, rel_path)
    if resolved is not None:
        try:
            if resolved.resolve() == dest_resolved:
                return True
        except OSError:
            pass
    return dest_resolved.as_posix().endswith("/" + rel)


def _note_open_claim_post_image(dest: Path, data: bytes) -> None:
    """Record the post-image digest on this thread's claim before the replace."""
    claim = getattr(_OPEN_CLAIM, "claim", None)
    if not isinstance(claim, _OpenClaim):
        return
    if not _path_matches_claim(dest, claim.sandbox, claim.rel_path):
        return
    digest = content_sha256_hex(data)
    with _idem_connect() as conn:
        conn.execute(
            "UPDATE write_idempotency_keys SET content_sha256 = ? "
            "WHERE idempotency_key = ? AND written_sha256 = ? AND created_at = ?",
            (digest, claim.key, WRITE_IDEM_PLACEHOLDER_SHA, claim.created_at),
        )


def _idempotency_db_ready() -> bool:
    """True when a key store already exists. Absent store means no pending rows."""
    from tools.filesystem._paths import SANDBOX_ROOT

    return (SANDBOX_ROOT / ".write-idempotency" / "keys.db").is_file()


def _classify_pending_for_dest(dest: Path, *, block_live: bool = False) -> list[str]:
    """Finalize or release other pending rows for ``dest``. Return live keys.

    Caller holds the path lock. A recorded post-image that matches the file
    finalizes the row. With no post-image, the row is classified only after
    its owner's flock is free. A live owner's row is neither finalized nor
    released. ``block_live`` also withholds a recorded match until that
    owner's flock is free, so a caller that must not change the file can wait.
    """
    if not _idempotency_db_ready():
        return []
    own = getattr(_OPEN_CLAIM, "claim", None)
    held: list[int] = []
    blocked: list[str] = []
    try:
        with _idem_connect() as conn:
            rows = conn.execute(
                "SELECT idempotency_key, sandbox, rel_path, written_sha256, "
                "content_sha256, created_at FROM write_idempotency_keys "
                "WHERE written_sha256 = ?",
                (WRITE_IDEM_PLACEHOLDER_SHA,),
            ).fetchall()
            for row in rows:
                sandbox = str(row["sandbox"])
                rel = str(row["rel_path"])
                if not _path_matches_claim(dest, sandbox, rel):
                    continue
                key = str(row["idempotency_key"])
                created_at = str(row["created_at"])
                if (
                    isinstance(own, _OpenClaim)
                    and key == own.key
                    and created_at == own.created_at
                ):
                    continue
                on_disk = _file_content_sha256_at(sandbox, rel)
                expected = str(row["content_sha256"])
                noted = _noted_post_image(expected)
                owner_live = False
                if not _self_holds_claim_lock(key):
                    foreign = _try_claim_lock_nb(key)
                    if foreign is None:
                        owner_live = True
                    else:
                        held.append(foreign)
                if owner_live and block_live:
                    blocked.append(key)
                    continue
                if noted is not None and on_disk is not None and on_disk == noted:
                    _finalize_write_idempotency_claim(
                        conn,
                        idempotency_key=key,
                        written_sha256=on_disk,
                        created_at=created_at,
                    )
                    continue
                if owner_live:
                    blocked.append(key)
                    continue
                digest = noted if noted is not None else _preview_digest(expected)
                if digest is not None and on_disk is not None and on_disk == digest:
                    _finalize_write_idempotency_claim(
                        conn,
                        idempotency_key=key,
                        written_sha256=on_disk,
                        created_at=created_at,
                    )
                    continue
                _abort_write_idempotency_claim(
                    conn, idempotency_key=key, created_at=created_at
                )
    finally:
        for fd in held:
            _release_claim_lock(fd)
    return blocked


def _settle_pending_for_dest(
    dest: Path, *, wait: bool = False
) -> dict[str, Any] | None:
    """Classify every other pending row for ``dest`` before its bytes change.

    Caller holds the path lock. No store means there is nothing to classify,
    and a keyless write must not create one. ``wait`` is for a caller that
    must not change the file while a live owner remains: it uses the existing
    claim wait, then classifies again. A live owner after that wait yields
    the existing in-flight refusal and leaves the file to the caller.
    """
    blocked = _classify_pending_for_dest(dest, block_live=wait)
    if not wait or not blocked:
        return None
    deadline = time.monotonic() + _CLAIM_WAIT_S
    held_fds: list[tuple[str, int]] = []
    still_blocked = False
    keys = _held_claim_keys()
    try:
        for key in blocked:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                still_blocked = True
                break
            acquired = _acquire_claim_lock(key, timeout_s=remaining)
            if acquired.fd is not None:
                keys.add(key)
                held_fds.append((key, acquired.fd))
            elif acquired.landed is None:
                still_blocked = True
        _classify_pending_for_dest(dest, block_live=True)
    finally:
        for key, fd in held_fds:
            keys.discard(key)
            _release_claim_lock(fd)
    if still_blocked:
        return dict(_IN_FLIGHT_RESULT)
    return None


def _begin_write_idempotency_claim(
    conn: sqlite3.Connection,
    *,
    idempotency_key: str,
    sandbox: str,
    rel_path: str,
    content_sha256: str,
    _retry_after_takeover: bool = False,
) -> dict[str, Any] | None:
    """Insert this caller's claim, or return a replay. Caller holds the flock.

    A pending row here belongs to a dead owner: its flock was acquired by this
    caller. ``_retry_after_takeover`` remains for callers that already replaced
    one dead row; it does not authorize a second insert.
    """
    row = conn.execute(
        "SELECT sandbox, rel_path, written_sha256, content_sha256, created_at "
        "FROM write_idempotency_keys WHERE idempotency_key = ? LIMIT 1",
        (idempotency_key,),
    ).fetchone()
    if row is not None and _idem_row_landed(row):
        return _replay_dict_from_row(row)
    if row is not None and not _idem_row_landed(row):
        reconciled = _try_reconcile_pending_row(
            conn, idempotency_key=idempotency_key, row=row
        )
        if _is_in_flight(reconciled):
            return dict(_IN_FLIGHT_RESULT)
        if reconciled is not None:
            return {
                "path": str(reconciled["path"]),
                "sandbox": str(reconciled["sandbox"]),
                "written_sha256": str(reconciled["written_sha256"]),
                "idempotent_replay": True,
            }
        _abort_write_idempotency_claim(
            conn,
            idempotency_key=idempotency_key,
            created_at=_row_created_at(row),
        )
    if _retry_after_takeover:
        return dict(_IN_FLIGHT_RESULT)
    created_at = _idem_now()
    try:
        conn.execute(
            "INSERT INTO write_idempotency_keys "
            "(idempotency_key, sandbox, rel_path, written_sha256, content_sha256, "
            "created_at) VALUES (?, ?, ?, ?, ?, ?)",
            (
                idempotency_key,
                sandbox,
                rel_path,
                WRITE_IDEM_PLACEHOLDER_SHA,
                _unnoted_content(content_sha256),
                created_at,
            ),
        )
    except sqlite3.IntegrityError:
        conn.rollback()
        return dict(_IN_FLIGHT_RESULT)
    _OPEN_CLAIM.claim = _OpenClaim(
        key=idempotency_key,
        created_at=created_at,
        sandbox=sandbox,
        rel_path=rel_path,
    )
    return None


def _wait_for_landed_row(
    *,
    idempotency_key: str,
    timeout_s: float = _CLAIM_WAIT_S,
) -> sqlite3.Row | None:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        with _idem_connect() as poll:
            row = poll.execute(
                "SELECT sandbox, rel_path, written_sha256 FROM write_idempotency_keys "
                "WHERE idempotency_key = ? LIMIT 1",
                (idempotency_key,),
            ).fetchone()
            if row is not None and _idem_row_landed(row):
                return row
        time.sleep(0.01)
    return None


def _finalize_write_idempotency_claim(
    conn: sqlite3.Connection,
    *,
    idempotency_key: str,
    written_sha256: str,
    created_at: str | None = None,
) -> None:
    if created_at is None:
        conn.execute(
            "UPDATE write_idempotency_keys SET written_sha256 = ? "
            "WHERE idempotency_key = ? AND written_sha256 = ?",
            (written_sha256, idempotency_key, WRITE_IDEM_PLACEHOLDER_SHA),
        )
        return
    conn.execute(
        "UPDATE write_idempotency_keys SET written_sha256 = ? "
        "WHERE idempotency_key = ? AND written_sha256 = ? AND created_at = ?",
        (written_sha256, idempotency_key, WRITE_IDEM_PLACEHOLDER_SHA, created_at),
    )


def _abort_write_idempotency_claim(
    conn: sqlite3.Connection,
    *,
    idempotency_key: str,
    created_at: str | None = None,
) -> None:
    if created_at is None:
        conn.execute(
            "DELETE FROM write_idempotency_keys "
            "WHERE idempotency_key = ? AND written_sha256 = ?",
            (idempotency_key, WRITE_IDEM_PLACEHOLDER_SHA),
        )
        return
    conn.execute(
        "DELETE FROM write_idempotency_keys "
        "WHERE idempotency_key = ? AND written_sha256 = ? AND created_at = ?",
        (idempotency_key, WRITE_IDEM_PLACEHOLDER_SHA, created_at),
    )


def _reconcile_or_abort_claim(claim: _OpenClaim) -> None:
    """Keep a claim whose file matches; drop it only when this claim did not land."""
    with _idem_connect() as conn:
        row = conn.execute(
            "SELECT sandbox, rel_path, written_sha256, content_sha256, created_at "
            "FROM write_idempotency_keys WHERE idempotency_key = ? LIMIT 1",
            (claim.key,),
        ).fetchone()
        if row is None or _idem_row_landed(row):
            return
        if str(row["created_at"]) != claim.created_at:
            return
        reconciled = _try_reconcile_pending_row(
            conn, idempotency_key=claim.key, row=row
        )
        if reconciled is None:
            _abort_write_idempotency_claim(
                conn, idempotency_key=claim.key, created_at=claim.created_at
            )


def _abort_claim(claim: _OpenClaim) -> None:
    with _idem_connect() as conn:
        _abort_write_idempotency_claim(
            conn, idempotency_key=claim.key, created_at=claim.created_at
        )


def _finalize_claim(claim: _OpenClaim, written_sha256: str) -> None:
    with _idem_connect() as conn:
        _finalize_write_idempotency_claim(
            conn,
            idempotency_key=claim.key,
            written_sha256=written_sha256,
            created_at=claim.created_at,
        )


def run_idempotent_write(
    *,
    idempotency_key: str | None,
    sandbox: str,
    rel_path: str,
    content_sha256: str,
    perform: Callable[[], dict[str, Any]],
    replay_result: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Run ``perform`` once per ``idempotency_key``; replays return the first receipt."""
    if not idempotency_key:
        return perform()
    normalized_path = rel_path.lstrip("/")
    acquired = _acquire_claim_lock(idempotency_key, timeout_s=_CLAIM_WAIT_S)
    if acquired.fd is None:
        if acquired.landed is not None:
            return _emit_replay(_replay_dict_from_row(acquired.landed), replay_result)
        return dict(_IN_FLIGHT_RESULT)
    held_keys = _held_claim_keys()
    held_keys.add(idempotency_key)
    try:
        with _idem_connect() as conn:
            replay = _begin_write_idempotency_claim(
                conn,
                idempotency_key=idempotency_key,
                sandbox=sandbox,
                rel_path=normalized_path,
                content_sha256=content_sha256,
            )
        if replay is not None:
            if replay.get("reason") == "idempotency_in_flight":
                return replay
            return _emit_replay(replay, replay_result)
        claim = getattr(_OPEN_CLAIM, "claim", None)
        try:
            try:
                result = perform()
            except Exception:
                if isinstance(claim, _OpenClaim):
                    _reconcile_or_abort_claim(claim)
                raise
            written = result.get("written_sha256") if isinstance(result, dict) else None
            if not isinstance(written, str) or not written:
                if isinstance(claim, _OpenClaim):
                    _abort_claim(claim)
                return result
            if isinstance(claim, _OpenClaim):
                _finalize_claim(claim, written)
            return result
        finally:
            _OPEN_CLAIM.claim = None
    finally:
        held_keys.discard(idempotency_key)
        if acquired.fd is not None:
            _release_claim_lock(acquired.fd)


def durable_write_bytes(
    dest: Path,
    data: bytes,
    *,
    expected_pre_image: str | None = None,
    already_locked: bool = False,
    retain_store_root: Path | None = None,
) -> str:
    """Write ``data`` after settling pending claims for ``dest`` under the path lock."""

    def _write() -> str:
        _settle_pending_for_dest(dest)
        _note_open_claim_post_image(dest, data)
        return _atomic_write_bytes(
            dest,
            data,
            expected_pre_image=expected_pre_image,
            already_locked=True,
            retain_store_root=retain_store_root,
        )

    if already_locked:
        return _write()
    with path_flock(dest):
        return _write()


def durable_write_text(
    dest: Path,
    content: str,
    *,
    expected_pre_image: str | None = None,
    already_locked: bool = False,
    retain_store_root: Path | None = None,
) -> str:
    """Write UTF-8 ``content`` after settling pending claims under the path lock."""
    return durable_write_bytes(
        dest,
        content.encode("utf-8"),
        expected_pre_image=expected_pre_image,
        already_locked=already_locked,
        retain_store_root=retain_store_root,
    )


def durable_rmw_text(
    dest: Path,
    transform: Callable[[str], str],
    *,
    expected_sha256: str | None = None,
    retain_store_root: Path | None = None,
    create_if_absent: bool = False,
    encoding_errors: str = "replace",
) -> RmwResult:
    """Read-modify-write, settling pending rows and recording the post-image first."""

    def _wrapped(before_text: str) -> str:
        _settle_pending_for_dest(dest)
        after_text = transform(before_text)
        _note_open_claim_post_image(dest, after_text.encode("utf-8"))
        return after_text

    return _atomic_rmw_text(
        dest,
        _wrapped,
        expected_sha256=expected_sha256,
        retain_store_root=retain_store_root,
        create_if_absent=create_if_absent,
        encoding_errors=encoding_errors,
    )


__all__ = [
    "HouseRulesSizeRejectedError",
    "PreImageMismatchError",
    "RmwResult",
    "SourceDigestMismatchError",
    "WriteVerifyError",
    "content_sha256_hex",
    "durable_copy_file",
    "durable_rmw_text",
    "durable_write_bytes",
    "durable_write_text",
    "finalize_atomic_replace",
    "lock_path_for",
    "lookup_write_by_idempotency_key",
    "path_flock",
    "retain_existing",
    "run_idempotent_write",
    "temp_path_for",
    "verify_persisted",
    "write_verify_error_dict",
]
