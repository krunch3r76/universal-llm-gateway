"""Turn routes - CRUD for individual turns within threads."""

from __future__ import annotations

import asyncio
from datetime import datetime
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, status
from fastapi.responses import JSONResponse
from openapi_mcp.binding import x_mcp

from ..auth import require_token
from ..body_auto_spill import (
    build_turn_created,
    prepare_body_for_insert,
    spill_error_http,
)
from ..checkpoint_auto_stamp_wiring import load_thread_tags
from ..checkpoint_windows_render import apply_checkpoint_windows_to_rows
from ..db import (
    TurnAlreadyAcknowledged,
    UnreadTurnsExist,
    bulk_mark_read_state,
    delete_turn,
    get_latest_turn,
    get_thread_turn_count,
    get_turn_by_number,
    get_turns,
    get_unread_thread_toc,
    insert_turn,
    mark_turn_read,
    normalize_thread_id,
    update_turn,
    update_turn_status,
)
from ..models import AgentName
from ..routes.threads.send_prep import (
    _raise_if_unexpanded_file_token,
    _resolve_send_supersedes,
)
from ..turns_models import (
    Attachment,
    Turn,
    TurnCreate,
    TurnCreated,
    TurnList,
    TurnReadStateBulk,
    TurnReadStateBulkResult,
    TurnStatus,
    TurnStatusUpdate,
    TurnUpdate,
    UnreadThreadToc,
    UnreadThreadTocRow,
    active_since_window_label,
    parse_active_since,
    prepare_from_agent_id,
)

router = APIRouter(dependencies=[Depends(require_token)])


def _turn_from_row(r: dict[str, Any]) -> Turn:
    """Map one database turn row into the API model with alias fields."""
    raw_attachments = r.get("attachments")
    attachments = (
        [Attachment(**a) for a in raw_attachments] if raw_attachments else None
    )
    return Turn.model_validate(
        {
            "id": r["id"],
            "thread": r["thread"],
            "turn_number": r["turn_number"],
            "from": r["from_agent"],
            "to": r["to_agent"],
            "subject": r["subject"],
            "body": r.get("body"),
            "status": r["status"],
            "supersedes_turn": r["supersedes_turn"],
            "created_at": r["created_at"],
            "read_at": r["read_at"],
            "attachments": attachments,
            "attested_by": r.get("attested_by"),
            "user_agent": r.get("user_agent"),
            "body_chars": r.get("body_chars"),
            "from_agent_id": r.get("from_agent_id"),
        }
    )


def _rows_to_turns(rows: list[dict[str, Any]]) -> list[Turn]:
    """Map turn rows to API models with batched CHECKPOINT windows rendering."""
    rendered = apply_checkpoint_windows_to_rows(rows)
    return [_turn_from_row(r) for r in rendered]


@router.post(
    "/turns",
    status_code=status.HTTP_201_CREATED,
    response_model=TurnCreated,
    openapi_extra=x_mcp("reply", tool="agent_bus", pipeline=True),
)
async def create_turn(turn: TurnCreate) -> TurnCreated:
    """Create one turn, enforcing unread and status invariants from storage logic.

    A whole-value ``$file:`` body is refused with 422 before spill or insert,
    including the deprecated reply binding on this same handler.
    """
    turn.thread = await asyncio.to_thread(normalize_thread_id, turn.thread)
    _raise_if_unexpanded_file_token(turn.body)
    thread_tags = await asyncio.to_thread(load_thread_tags, turn.thread)
    from ..seat_registration_gate import (
        apply_standing_bind,
        seat_registration_refusal,
    )

    standing_refusal = await asyncio.to_thread(
        apply_standing_bind,
        thread_id=turn.thread,
        from_agent=turn.from_agent,
        body=turn.body,
        tags=thread_tags,
    )
    if standing_refusal is not None:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=standing_refusal,
        )
    thread_tags = await asyncio.to_thread(load_thread_tags, turn.thread)
    seat_refusal = await asyncio.to_thread(
        seat_registration_refusal,
        thread_id=turn.thread,
        from_agent=turn.from_agent,
        subject=turn.subject,
        body=turn.body,
        tags=thread_tags,
    )
    if seat_refusal is not None:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=seat_refusal,
        )
    from ..house_paste_lane_gate import assert_house_paste_lane_gate

    try:
        prior_turn = await asyncio.to_thread(get_latest_turn, turn.thread)
    except Exception:
        from universal_logging import get_logger

        get_logger(__name__).warning(
            "get_latest_turn failed: thread=%s",
            turn.thread,
            exc_info=True,
        )
        prior_turn = None
    await asyncio.to_thread(
        assert_house_paste_lane_gate,
        thread_id=turn.thread,
        from_agent=turn.from_agent,
        subject=turn.subject,
        body=turn.body,
        tags=thread_tags,
        prior_turn=prior_turn,
    )
    storage_supersedes, echo_turn_number, echo_turn_id = await asyncio.to_thread(
        _resolve_send_supersedes,
        thread_id=turn.thread,
        subject=turn.subject,
        thread_tags=thread_tags,
        turn_number=turn.supersedes_turn,
        turn_id_alias=turn.supersedes_turn_id,
    )
    try:
        prepared = await asyncio.to_thread(
            prepare_body_for_insert,
            thread=turn.thread,
            subject=turn.subject,
            body=turn.body,
            from_agent=turn.from_agent,
            allow_long_body=turn.allow_long_body,
            thread_tags=thread_tags,
            supersedes_turn=echo_turn_number,
        )
    except Exception as exc:
        mapped = spill_error_http(exc, thread_id=turn.thread)
        if mapped is None:
            raise
        status_code, detail = mapped
        raise HTTPException(status_code=status_code, detail=detail) from exc
    from ..notice_closeout_dedupe import (
        find_duplicate_notice_closeout,
        json_turn_replay,
    )

    duplicate = await asyncio.to_thread(
        find_duplicate_notice_closeout,
        turn.thread,
        from_agent=turn.from_agent,
        subject=turn.subject,
        body=prepared.body,
    )
    if duplicate is not None:
        return json_turn_replay(duplicate)
    att_dicts = [a.model_dump() for a in turn.attachments] if turn.attachments else None
    stored_from_agent_id, from_agent_warning = prepare_from_agent_id(turn.from_agent_id)
    try:
        turn_id, ts, turn_number, claimed_existing = await asyncio.to_thread(
            insert_turn,
            thread=turn.thread,
            from_agent=turn.from_agent,
            to_agent=turn.to,
            subject=turn.subject,
            body=prepared.body,
            status=turn.status,
            thread_slug=turn.thread_slug,
            after_turn=turn.after_turn,
            supersedes_turn=storage_supersedes,
            attachments=att_dicts,
            on_behalf=turn.on_behalf,
            attested_by=turn.attested_by,
            user_agent=turn.user_agent,
            from_agent_id=stored_from_agent_id,
        )
        if claimed_existing:
            from ..db.turns import get_turn_by_notice_closeout_key
            from ..notice_closeout_dedupe import notice_closeout_key_for_send

            closeout_key = notice_closeout_key_for_send(
                from_agent=turn.from_agent,
                subject=turn.subject,
                body=prepared.body,
            )
            if closeout_key is not None:
                duplicate_row = await asyncio.to_thread(
                    get_turn_by_notice_closeout_key,
                    thread=turn.thread,
                    from_agent=turn.from_agent,
                    notice_closeout_key=closeout_key,
                )
                if duplicate_row is not None:
                    return json_turn_replay(duplicate_row)
    except UnreadTurnsExist as e:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=e.to_detail(),
        )
    except ValueError as e:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail={"error": str(e), "reason": "supersedes_turn_invalid"},
        ) from e
    try:
        from agent_bus_store.open_children import mark_harvested_closeouts

        await asyncio.to_thread(
            mark_harvested_closeouts,
            parent_thread_id=turn.thread,
            body=turn.body,
            from_agent=turn.from_agent,
        )
    except Exception:
        from universal_logging import get_logger

        get_logger(__name__).warning(
            "mark_harvested_closeouts failed: thread=%s",
            turn.thread,
            exc_info=True,
        )
    try:
        loop = asyncio.get_running_loop()
        loop.run_in_executor(
            None,
            lambda: _maybe_trigger_implement_closeout(
                thread=turn.thread, body=prepared.body
            ),
        )
    except Exception:
        pass
    try:
        from agent_bus_store.disposition import (
            maybe_auto_close_after_implement_handoff_reply,
        )

        await asyncio.to_thread(
            maybe_auto_close_after_implement_handoff_reply,
            turn.thread,
            turn_number=turn_number,
            from_agent=turn.from_agent,
        )
    except Exception:
        from universal_logging import get_logger

        get_logger(__name__).warning(
            "auto-close after implement reply failed: thread=%s turn=%s",
            turn.thread,
            turn_number,
            exc_info=True,
        )
    try:
        from ..operator_observability_hooks import (
            after_turn_created,
            schedule_producer1_dispatch_from_result,
        )

        producer1_result = await asyncio.to_thread(
            after_turn_created,
            thread_id=turn.thread,
            to_agent=turn.to,
            from_agent=turn.from_agent,
            subject=turn.subject,
            turn_number=turn_number,
            user_agent=turn.user_agent,
        )
        if producer1_result and producer1_result.get("needs_deferred_dispatch"):
            try:
                await asyncio.to_thread(
                    schedule_producer1_dispatch_from_result,
                    producer1_result,
                )
            except Exception:
                pass
    except Exception:
        from universal_logging import get_logger

        get_logger(__name__).warning(
            "owed_wake after turn create failed: thread=%s turn=%s",
            turn.thread,
            turn_number,
            exc_info=True,
        )
    created = await asyncio.to_thread(
        build_turn_created,
        prepared,
        turn_id=turn_id,
        thread=turn.thread,
        turn_number=turn_number,
        created_at=datetime.fromisoformat(ts),
        from_agent=turn.from_agent,
        to_agent=turn.to,
        subject=turn.subject,
        superseded_turn_number=echo_turn_number,
        superseded_turn_id=echo_turn_id,
        thread_tags=thread_tags,
        supersedes_turn=turn.supersedes_turn or turn.supersedes_turn_id,
        on_behalf=turn.on_behalf,
        from_agent_id=stored_from_agent_id,
        warning=from_agent_warning,
    )
    return created


def _maybe_trigger_implement_closeout(*, thread: str, body: str | None) -> None:
    from agent_bus_store.closeout_trigger import maybe_trigger_closeout

    maybe_trigger_closeout(thread=thread, body=body)


@router.get(
    "/turns",
    response_model=TurnList,
    openapi_extra=x_mcp("fetch", tool="agent_bus"),
)
async def list_turns(
    thread: str | None = Query(None),
    to: AgentName | None = Query(None),
    unread: bool = Query(False),
    turn_status: TurnStatus | None = Query(None, alias="status"),
    last: int | None = Query(None),
    limit: int | None = Query(None, ge=1, le=500),
    compact: bool = Query(False),
    mark_read_flag: bool = Query(False, alias="mark_read"),
    include_superseded: bool = Query(False),
    after_turn: int | None = Query(
        None,
        ge=0,
        description=(
            "Return turns with turn_number > after_turn, oldest-first. "
            "Omit for tip window (newest-first). Not the POST unread guard."
        ),
    ),
    mark_read_seat: AgentName | None = Query(
        None,
        description=(
            "Seat whose read pointers mark_read updates — does not filter results. "
            "Used when mark_read=true without a to= inbox filter."
        ),
    ),
) -> TurnList:
    """List turns with optional filters and optional mark-read side effects."""
    if thread is not None:
        thread = normalize_thread_id(thread)
    fetch_last = last if last is not None else limit
    mark_read_limit: int | None = None
    if after_turn is not None and last is not None:
        fetch_last = last + 1
        if mark_read_flag:
            mark_read_limit = last
    rows = get_turns(
        thread=thread,
        to=to,
        unread=unread,
        status=turn_status,
        last=fetch_last,
        compact=compact,
        mark_read=mark_read_flag,
        mark_read_seat=mark_read_seat,
        include_superseded=include_superseded,
        after_turn=after_turn,
        mark_read_limit=mark_read_limit,
    )
    truncated = False
    next_after_turn: int | None = None
    if after_turn is not None and last is not None and len(rows) > last:
        truncated = True
        rows = rows[:last]
        if rows:
            next_after_turn = int(rows[-1]["turn_number"])
    return TurnList(
        turns=_rows_to_turns(rows),
        truncated=truncated,
        next_after_turn=next_after_turn,
    )


@router.get(
    "/turns/unread-toc",
    response_model=UnreadThreadToc,
    openapi_extra=x_mcp("fetch_unread", tool="agent_bus"),
)
async def list_unread_thread_toc(
    to: AgentName = Query(...),
    mark_read_flag: bool = Query(False, alias="mark_read"),
    active_since: str | None = Query(None),
    limit: int = Query(50, ge=1, le=500),
    all_flag: bool = Query(False, alias="all"),
) -> UnreadThreadToc:
    """Recipient-scoped unread inbox digest: enriched, windowed, bounded."""
    try:
        cutoff = None if all_flag else parse_active_since(active_since)
    except ValueError:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail={
                "code": "invalid_active_since",
                "message": f"Invalid active_since value: {active_since!r}",
            },
        )
    rows, marked, total_threads, total_turns, truncated = get_unread_thread_toc(
        to=to,
        mark_read=mark_read_flag,
        active_since=cutoff,
        limit=limit,
        all_threads=all_flag,
    )
    toc_rows = [
        UnreadThreadTocRow(
            thread=r["thread"],
            unread_count=r["unread_count"],
            latest_turn_number=r["latest_turn_number"],
            slug=r["slug"],
            last_subject=r.get("last_subject"),
            last_activity_at=datetime.fromisoformat(r["last_activity_at"]),
            parent_thread=r.get("parent_thread"),
            lane_role=r.get("lane_role"),
        )
        for r in rows
    ]
    window_label = active_since if active_since is not None else None
    if window_label is None and not all_flag:
        window_label = active_since_window_label(None)
    return UnreadThreadToc(
        threads=toc_rows,
        total_unread_threads=total_threads,
        total_unread_turns=total_turns,
        marked_read=marked,
        truncated=truncated,
        active_since=window_label,
    )


@router.patch("/turns/{turn_id}/read")
async def mark_turn_read_route(
    turn_id: int,
    mark_read_seat: AgentName | None = Query(None),
) -> dict[str, str]:
    """Mark a turn read and return the persisted read timestamp."""
    read_at = mark_turn_read(turn_id, seat=mark_read_seat)
    if read_at is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Turn {turn_id} not found",
        )
    return {"status": "ok", "read_at": read_at}


@router.patch(
    "/turns/{turn_id}",
    response_model=Turn,
    openapi_extra=x_mcp("update", tool="agent_bus"),
)
async def update_turn_route(turn_id: int, body: TurnUpdate) -> Turn:
    """Update mutable turn fields while rejecting already acknowledged turns.

    A whole-value ``$file:`` body or append is refused with 422 before the
    row is replaced or concatenated.
    """
    if body.subject is None and body.body is None and body.append is None:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="At least one of subject, body, or append required",
        )
    _raise_if_unexpanded_file_token(body.body)
    _raise_if_unexpanded_file_token(body.append)
    try:
        row = update_turn(
            turn_id,
            subject=body.subject,
            body=body.body,
            append=body.append,
        )
    except ValueError as e:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(e),
        )
    except TurnAlreadyAcknowledged as e:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=e.to_detail(action="modify"),
        )
    if row is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Turn {turn_id} not found",
        )
    return _rows_to_turns([row])[0]


@router.patch("/turns/{turn_id}/status")
async def update_turn_status_route(
    turn_id: int, body: TurnStatusUpdate
) -> dict[str, str]:
    """Set a turn status, including supersede linkage validation semantics."""
    if body.status == TurnStatus.SUPERSEDED and body.supersedes_turn is None:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="supersedes_turn required when status is 'superseded'",
        )
    if body.status != TurnStatus.SUPERSEDED and body.supersedes_turn is not None:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="supersedes_turn must be null when status is not 'superseded'",
        )
    if not update_turn_status(
        turn_id, status=body.status, supersedes_turn=body.supersedes_turn
    ):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Turn {turn_id} not found",
        )
    return {"status": "ok"}


@router.delete(
    "/turns/{turn_id}",
    openapi_extra=x_mcp("delete_turn", tool="agent_bus"),
)
async def delete_turn_route(
    turn_id: int,
    force: bool = Query(False),
) -> dict[str, Any]:
    """Delete a turn, respecting read-protection unless force is explicitly set."""
    try:
        return delete_turn(turn_id, force=force)
    except KeyError:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Turn {turn_id} not found",
        )
    except TurnAlreadyAcknowledged as e:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=e.to_detail(action="delete"),
        )


@router.get(
    "/turns/by-number",
    response_model=Turn,
    openapi_extra=x_mcp("get", tool="agent_bus"),
)
async def get_turn_by_number_route(
    thread: str | None = Query(None),
    turn_number: str | None = Query(None),
    idempotency_key: str | None = Query(None, min_length=8, max_length=128),
) -> Turn:
    """Look up a turn by thread + turn_number, or classify a keyed write by key."""
    if idempotency_key is not None:
        if thread is not None or turn_number is not None:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail={
                    "code": "get_turn_selector_conflict",
                    "message": (
                        "Pass idempotency_key alone, or thread with turn_number, not both"
                    ),
                },
            )
        from ..db.send_idempotency import lookup_write_by_idempotency_key

        landed = await asyncio.to_thread(
            lookup_write_by_idempotency_key, idempotency_key
        )
        if landed is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=(
                    f"No write is recorded for idempotency_key {idempotency_key!r}"
                ),
            )
        row, digest = landed
        turn = _rows_to_turns([row])[0]
        return JSONResponse(
            status_code=status.HTTP_200_OK,
            content={
                "turn": turn.model_dump(mode="json", by_alias=True),
                "data": {"body_sha256": digest},
            },
        )
    if thread is None or turn_number is None:
        missing: list[dict[str, Any]] = []
        if thread is None:
            missing.append(
                {
                    "type": "missing",
                    "loc": ["query", "thread"],
                    "msg": "Field required",
                    "input": None,
                }
            )
        if turn_number is None:
            missing.append(
                {
                    "type": "missing",
                    "loc": ["query", "turn_number"],
                    "msg": "Field required",
                    "input": None,
                }
            )
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=missing,
        )
    thread = normalize_thread_id(thread)
    if turn_number == "latest":
        turn_count = get_thread_turn_count(thread)
        if turn_count == 0:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail={
                    "code": "empty_thread",
                    "message": f"No turns in thread {thread}",
                    "data": {"turn_count": 0},
                },
            )
        row = get_latest_turn(thread)
    else:
        try:
            tn = int(turn_number)
        except ValueError:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail={
                    "code": "invalid_turn_number",
                    "message": f"turn_number must be int or 'latest', got {turn_number!r}",
                },
            )
        row = get_turn_by_number(thread, tn)
    if row is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Turn {turn_number} not found in thread {thread}",
        )
    return _rows_to_turns([row])[0]


@router.patch(
    "/threads/{thread_id}/turns/read-state",
    response_model=TurnReadStateBulkResult,
    openapi_extra=x_mcp("mark_read", tool="agent_bus"),
)
async def bulk_mark_read_state_route(
    thread_id: str, body: TurnReadStateBulk
) -> TurnReadStateBulkResult:
    """Bulk mark read — ``turn_numbers[]`` XOR ``through_turn`` (+ ``agent``)."""
    has_list = body.turn_numbers is not None
    has_through = body.through_turn is not None
    if has_list == has_through:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail={
                "code": "read_state_xor_violation",
                "message": "Provide exactly one of turn_numbers or through_turn",
            },
        )
    if has_through and body.agent is None:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail={
                "code": "through_turn_requires_agent",
                "message": "through_turn requires agent",
            },
        )
    thread_id = normalize_thread_id(thread_id)
    try:
        marked = bulk_mark_read_state(
            thread=thread_id,
            turn_numbers=body.turn_numbers,
            through_turn=body.through_turn,
            agent=body.agent,
        )
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=str(exc),
        )
    return TurnReadStateBulkResult(marked_read=marked)


@router.get("/turns/since")
async def turns_since_route(
    after_id: int = Query(...), limit: int = Query(default=50)
) -> dict[str, Any]:
    """Compact turns with id greater than after_id, oldest first, no body."""
    from ..db.endpoint_wake_ledger import list_turns_since

    return {"turns": list_turns_since(after_id, limit)}
