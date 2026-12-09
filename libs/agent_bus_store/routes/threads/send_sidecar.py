"""E4 send path: thread id -> sidecar write -> turn insert."""

from __future__ import annotations

from datetime import datetime

from fastapi import HTTPException, status

from ...body_auto_spill import PreparedBody, build_turn_created
from ...checkpoint_auto_stamp_wiring import load_thread_tags
from ...checkpoint_projection import CheckpointBodyTooLargeError
from ...checkpoint_projection_wiring import maybe_project_checkpoint_body
from ...db import close_thread, get_latest_turn, get_thread, normalize_thread_id
from ...db.thread_idempotency import committed_first_turn
from ...db.thread_mint import mint_thread
from ...db.turns import SlugExists
from ...enrollment_guard import EnrollmentTagError
from ...thread_classification import ThreadClassificationError
from ...turns_models import (
    TurnSendCreate,
    TurnSendCreated,
    post_mint_detail,
    sidecar_content_is_unexpanded_shell,
    sidecar_content_limit_error,
    sidecar_unexpanded_shell_envelope,
    sidecar_write_failed_envelope,
    slug_exists_detail,
    turn_body_limit_error,
)
from .crud import _raise_enrollment_denied
from .detail import _thread_detail
from .send_prep import (
    _bind_lane_on_send,
    _maybe_auto_bind_lane_on_send,
    _raise_if_turn_body_over_limit,
    _raise_post_mint_http,
    _resolve_send_supersedes,
    _validate_lane_bind_pre_mint,
    apply_maestro_compose_reroute,
    honor_continue_send_tags,
)


def _send_with_sidecar(body: TurnSendCreate) -> tuple[TurnSendCreated, dict | None]:
    """E4 send path: thread id → sidecar write → turn insert."""
    from cortex_store.dispatch_ops._thread_sidecar import (
        SidecarWriteError,
        append_sidecar_pointer_line,
        write_thread_sidecar_for_send,
    )

    from ...db.turns import (
        FirstTurnAuthorConflict,
        UnreadTurnsExist,
        insert_turn,
        mark_sender_unread_in_thread,
    )
    from ...events.lifecycle import (
        emit_sidecar_orphaned,
        emit_sidecar_written,
        emit_thread_orphaned,
    )

    sidecar_content = body.sidecar_content or ""
    if sidecar_content_is_unexpanded_shell(sidecar_content):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=sidecar_unexpanded_shell_envelope(),
        )
    if error_detail := sidecar_content_limit_error(sidecar_content):
        raise HTTPException(
            status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
            detail=error_detail,
        )

    apply_maestro_compose_reroute(body)

    has_new_slug = body.new_slug is not None
    att_dicts = [a.model_dump() for a in body.attachments] if body.attachments else None
    thread_id: str | None = None
    send_path: str
    claim_first_turn = False
    idempotent_replay = False

    if has_new_slug:
        if body.after_turn is not None and body.after_turn > 0:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail={
                    "error": "after_turn > 0 is invalid on the new_slug (new-thread) path",
                    "reason": "after_turn_not_valid_on_new_thread",
                },
            )
        if body.supersedes_turn is not None:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail={
                    "error": (
                        "supersedes_turn is only valid on the continue (thread=) path"
                    ),
                    "reason": "supersedes_turn_not_valid_on_new_thread",
                },
            )
        _validate_lane_bind_pre_mint(body)
        _raise_if_turn_body_over_limit(
            body.body, allow_long_body=body.allow_long_body
        )
        try:
            thread_row, _mint_ms = mint_thread(
                slug=body.new_slug,
                summary=body.summary,
                tags=body.tags or [],
                lifecycle_state=body.lifecycle_state,
                enroll_charter_runner=body.enroll_charter_runner,
                strict_slug=True,
                idempotency_key=body.idempotency_key,
            )
        except SlugExists as exc:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=slug_exists_detail(
                    slug=exc.slug,
                    existing_thread_id=exc.existing_thread_id,
                ),
            ) from exc
        except (EnrollmentTagError, ThreadClassificationError) as exc:
            _raise_enrollment_denied(exc)
            raise
        thread_id = thread_row["id"]
        send_path = "new_thread"
        idempotent_replay = bool(thread_row.get("idempotent_replay"))
        claim_first_turn = bool(idempotent_replay or body.idempotency_key)
        if thread_row.get("idempotent_replay"):
            existing = committed_first_turn(thread_id)
            if existing is not None:
                created_at = existing["created_at"]
                if isinstance(created_at, str):
                    created_dt = datetime.fromisoformat(created_at)
                else:
                    created_dt = created_at
                return (
                    TurnSendCreated(
                        send_path="new_thread",
                        thread=_thread_detail(thread_row),
                        turn=build_turn_created(
                            PreparedBody(body=str(existing.get("body") or "")),
                            turn_id=int(existing["id"]),
                            thread=thread_id,
                            turn_number=int(existing["turn_number"]),
                            created_at=created_dt,
                            from_agent=str(existing.get("from_agent") or body.from_agent),
                            to_agent=str(existing.get("to_agent") or body.to),
                            subject=str(existing.get("subject") or body.subject),
                        ),
                        idempotent_replay=True,
                    ),
                    None,
                )
        _bind_lane_on_send(body=body, thread_id=thread_id)
    else:
        thread_id = normalize_thread_id(body.thread)
        if get_thread(thread_id) is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Thread {thread_id} not found",
            )
        if body.lifecycle_state is not None:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail={
                    "error": (
                        "lifecycle_state is only valid on the new_slug (new-thread) path"
                    ),
                    "reason": "lifecycle_state_not_valid_on_continue",
                },
            )
        _maybe_auto_bind_lane_on_send(body=body, thread_id=thread_id)
        send_path = "continue"
        from ...house_paste_lane_gate import assert_house_paste_lane_gate

        continue_tags = load_thread_tags(thread_id)
        try:
            prior_turn = get_latest_turn(thread_id)
        except Exception:
            from universal_logging import get_logger

            get_logger(__name__).warning(
                "get_latest_turn failed: thread=%s",
                thread_id,
                exc_info=True,
            )
            prior_turn = None
        assert_house_paste_lane_gate(
            thread_id=thread_id,
            from_agent=body.from_agent,
            subject=body.subject,
            body=body.body,
            tags=continue_tags,
            prior_turn=prior_turn,
        )

    assert thread_id is not None
    try:
        sidecar = write_thread_sidecar_for_send(
            thread=thread_id,
            subject=body.subject,
            content=body.sidecar_content or "",
            from_agent=body.from_agent,
            sidecar_slug=body.sidecar_slug,
        )
    except SidecarWriteError as exc:
        detail = sidecar_write_failed_envelope(
            thread_id=thread_id,
            error=str(exc),
        )
        if send_path == "new_thread":
            _raise_post_mint_http(
                thread_id=thread_id,
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail=detail,
                orphan_reason="sidecar_write_failed",
            )
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=detail,
        ) from exc

    try:
        turn_body = maybe_project_checkpoint_body(
            thread=thread_id,
            subject=body.subject,
            body=body.body,
        )
    except CheckpointBodyTooLargeError as exc:
        if send_path == "new_thread":
            _raise_post_mint_http(
                thread_id=thread_id,
                status_code=413,
                detail=exc.envelope,
                orphan_reason="checkpoint_body_too_large",
            )
        raise HTTPException(status_code=413, detail=exc.envelope) from exc

    final_body = append_sidecar_pointer_line(turn_body, sidecar_uri=sidecar.uri)
    if error_detail := turn_body_limit_error(
        final_body,
        allow_long_body=body.allow_long_body,
    ):
        if send_path == "new_thread":
            _raise_post_mint_http(
                thread_id=thread_id,
                status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
                detail=error_detail,
                orphan_reason="body_too_large",
            )
        raise HTTPException(
            status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
            detail=error_detail,
        )

    effective_after = body.after_turn if body.after_turn and body.after_turn > 0 else None
    thread_tags = load_thread_tags(thread_id)
    storage_supersedes, echo_turn_number, echo_turn_id = _resolve_send_supersedes(
        thread_id=thread_id,
        subject=body.subject,
        thread_tags=thread_tags,
        turn_number=body.supersedes_turn,
        turn_id_alias=body.supersedes_turn_id,
    )
    from ...turns_models import prepare_from_agent_id

    stored_from_agent_id, from_agent_warning = prepare_from_agent_id(body.from_agent_id)
    if send_path == "continue" and body.tags:
        try:
            honor_continue_send_tags(
                thread_id=thread_id,
                tags=body.tags,
                enroll_charter_runner=body.enroll_charter_runner,
            )
        except (EnrollmentTagError, ThreadClassificationError) as exc:
            _raise_enrollment_denied(exc)
            raise
        thread_tags = load_thread_tags(thread_id)
    try:
        turn_id, ts, turn_number, claimed_existing = insert_turn(
            thread=thread_id,
            from_agent=body.from_agent,
            to_agent=body.to,
            subject=body.subject,
            body=final_body,
            status=body.status,
            after_turn=effective_after,
            supersedes_turn=storage_supersedes,
            attachments=att_dicts,
            idempotent_first_turn=claim_first_turn,
            attested_by=body.attested_by,
            user_agent=body.user_agent,
            from_agent_id=stored_from_agent_id,
        )
    except UnreadTurnsExist as exc:
        detail = exc.to_detail()
        if send_path == "new_thread":
            _raise_post_mint_http(
                thread_id=thread_id,
                status_code=status.HTTP_409_CONFLICT,
                detail=detail,
                orphan_reason="unread_turns_exist",
            )
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=detail,
        ) from exc
    except ValueError as exc:
        detail = {"error": str(exc), "reason": "supersedes_turn_invalid"}
        if send_path == "new_thread":
            _raise_post_mint_http(
                thread_id=thread_id,
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail=detail,
                orphan_reason="supersedes_turn_invalid",
            )
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=detail,
        ) from exc
    except FirstTurnAuthorConflict as exc:
        emit_sidecar_orphaned(
            uri=sidecar.uri,
            error=str(exc),
            thread_id=thread_id,
        )
        detail = exc.to_detail()
        if send_path == "new_thread":
            emit_thread_orphaned(
                thread_id=thread_id,
                reason="first_turn_author_conflict",
                error="first_turn_author_conflict",
            )
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=post_mint_detail(detail, thread_id=thread_id),
            ) from exc
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=detail,
        ) from exc
    except Exception as exc:
        emit_sidecar_orphaned(
            uri=sidecar.uri,
            error=str(exc),
            thread_id=thread_id,
        )
        detail = {
            "code": "turn_insert_failed",
            "reason": "turn_insert_failed",
            "message": "Turn insert failed after sidecar write; sidecar file may be orphaned.",
            "retryable": True,
            "source": "agent_bus_store.send",
            "data": {"thread_id": thread_id, "sidecar_uri": sidecar.uri},
        }
        if send_path == "new_thread":
            emit_thread_orphaned(
                thread_id=thread_id,
                reason="turn_insert_failed",
                error="turn_insert_failed",
            )
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail=post_mint_detail(detail, thread_id=thread_id),
            ) from exc
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=detail,
        ) from exc

    marked_read = 0
    if body.mark_read:
        through = effective_after if effective_after else turn_number - 1
        marked_read = mark_sender_unread_in_thread(
            thread=thread_id,
            from_agent=body.from_agent,
            through_turn=through,
        )
    if body.close:
        close_thread(thread_id, mark_all_read=True)

    response_sidecar_uri = sidecar.uri
    response_sidecar_sha = sidecar.sha256
    response_body = final_body
    if claimed_existing:
        existing = committed_first_turn(thread_id)
        if existing is not None:
            response_body = str(existing.get("body") or "")
        emit_sidecar_orphaned(
            uri=sidecar.uri,
            error="turn 1 already claimed by a concurrent send",
            thread_id=thread_id,
        )
        idempotent_replay = True
        response_sidecar_uri = None
        response_sidecar_sha = None
    else:
        idempotent_replay = False
        emit_sidecar_written(
            thread=thread_id,
            turn_number=turn_number,
            uri=sidecar.uri,
            sha256=sidecar.sha256,
            bytes_written=sidecar.body_chars,
        )

    turn_created = build_turn_created(
        PreparedBody(
            body=response_body,
            sidecar_uri=response_sidecar_uri,
            sidecar_sha256=response_sidecar_sha,
        ),
        turn_id=turn_id,
        thread=thread_id,
        turn_number=turn_number,
        created_at=datetime.fromisoformat(ts),
        from_agent=body.from_agent,
        to_agent=body.to,
        subject=body.subject,
        superseded_turn_number=echo_turn_number,
        superseded_turn_id=echo_turn_id,
        thread_tags=thread_tags,
        supersedes_turn=echo_turn_number,
        from_agent_id=stored_from_agent_id,
        warning=from_agent_warning,
    )
    thread_row = get_thread(thread_id)
    if thread_row is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Thread {thread_id} not found",
        )
    producer1_result = None
    if send_path == "continue" and not idempotent_replay:
        from ...operator_observability_hooks import after_turn_created

        producer1_result = after_turn_created(
            thread_id=thread_id,
            to_agent=body.to,
            from_agent=body.from_agent,
            subject=body.subject,
            turn_number=turn_number,
            user_agent=body.user_agent,
        )
    return (
        TurnSendCreated(
            send_path=send_path,  # type: ignore[arg-type]
            thread=_thread_detail(thread_row),
            turn=turn_created,
            marked_read=marked_read,
            sidecar_uri=response_sidecar_uri,
            sidecar_sha256=response_sidecar_sha,
            idempotent_replay=idempotent_replay,
        ),
        producer1_result,
    )
