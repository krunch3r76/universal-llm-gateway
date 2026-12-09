"""Unified send route: continue an existing thread or create-by-new_slug."""

from __future__ import annotations

import asyncio
from datetime import datetime
from typing import Any

from fastapi import HTTPException, status
from fastapi.responses import JSONResponse
from openapi_mcp.binding import x_mcp

from ...body_auto_spill import build_turn_created, prepare_body_for_insert
from ...checkpoint_auto_stamp_wiring import load_thread_tags
from ...db import (
    SlugExists,
    create_turn,
    get_latest_turn,
    get_thread,
    normalize_thread_id,
)
from ...db.turns import UnreadTurnsExist
from ...enrollment_guard import EnrollmentTagError
from ...resume_fence_citation import check_send_citation_gate, release_on_clean_send
from ...thread_classification import ThreadClassificationError
from ...turns_models import TurnSendCreate, TurnSendCreated, slug_exists_detail
from . import router
from .crud import _raise_enrollment_denied
from .detail import _thread_detail
from .new_thread_send import run_new_thread_send
from .send_prep import (
    _maybe_auto_bind_lane_on_send,
    _raise_if_maestro_milestone_body_over_limit,
    _raise_if_turn_body_over_limit,
    _raise_if_unexpanded_file_token,
    _raise_spill_http,
    _resolve_send_supersedes,
    _validate_lane_bind_pre_mint,
    apply_maestro_compose_reroute,
    honor_continue_send_tags,
)
from .send_sidecar import _send_with_sidecar


def _send_xor_violation(*, provided: list[str]) -> dict[str, object]:
    if provided:
        message = "thread and new_slug are mutually exclusive — provide exactly one"
    else:
        message = "exactly one of thread or new_slug is required — neither was provided"
    return {
        "error": message,
        "reason": "send_xor_violation",
        "provided": provided,
        "required": "exactly_one_of_thread_or_new_slug",
    }


@router.post(
    "/threads/send",
    status_code=status.HTTP_201_CREATED,
    response_model=TurnSendCreated,
    openapi_extra=x_mcp("send", tool="agent_bus"),
)
async def send_route(body: TurnSendCreate) -> TurnSendCreated:
    """Unified send: create new thread (new_slug) OR continue existing (thread)."""
    has_new_slug = body.new_slug is not None
    has_thread = bool(body.thread)
    if has_new_slug and has_thread:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=_send_xor_violation(provided=["thread", "new_slug"]),
        )
    if not has_new_slug and not has_thread:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=_send_xor_violation(provided=[]),
        )
    _raise_if_unexpanded_file_token(body.body)
    _raise_if_unexpanded_file_token(body.sidecar_content)
    apply_maestro_compose_reroute(body)
    _raise_if_maestro_milestone_body_over_limit(body)
    if body.sidecar_content is not None:
        created, producer1_result = await asyncio.to_thread(_send_with_sidecar, body)
        if producer1_result and producer1_result.get("needs_deferred_dispatch"):
            try:
                from ...operator_observability_hooks import (
                    schedule_producer1_dispatch_from_result,
                )

                await asyncio.to_thread(
                    schedule_producer1_dispatch_from_result,
                    producer1_result,
                )
            except Exception:
                pass
        if created.idempotent_replay:
            content = created.model_dump(mode="json")
            content["idempotent_replay"] = True
            thread_dump = content.get("thread")
            if isinstance(thread_dump, dict):
                thread_dump["idempotent_replay"] = True
            return JSONResponse(status_code=status.HTTP_200_OK, content=content)
        return created
    att_dicts = [a.model_dump() for a in body.attachments] if body.attachments else None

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
        _raise_if_turn_body_over_limit(body.body, allow_long_body=body.allow_long_body)
        from ...turns_models import prepare_from_agent_id as _prep_fa_id

        stored_fa_id, fa_warning = _prep_fa_id(body.from_agent_id)
        try:
            thread_row, turn_id, ts, turn_number, prepared = await asyncio.to_thread(
                run_new_thread_send,
                route="send",
                strict_slug=True,
                slug=body.new_slug,
                summary=body.summary,
                tags=body.tags or [],
                lifecycle_state=body.lifecycle_state,
                enroll_charter_runner=body.enroll_charter_runner,
                from_agent=body.from_agent,
                to_agent=body.to,
                subject=body.subject,
                body=body.body,
                turn_status=body.status,
                attachments=att_dicts,
                allow_long_body=body.allow_long_body,
                lane_bind_body=body,
                idempotency_key=body.idempotency_key,
                attested_by=body.attested_by,
                user_agent=body.user_agent,
                from_agent_id=stored_fa_id,
            )
        except (EnrollmentTagError, ThreadClassificationError) as exc:
            _raise_enrollment_denied(exc)
            raise
        except SlugExists as exc:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=slug_exists_detail(
                    slug=exc.slug,
                    existing_thread_id=exc.existing_thread_id,
                ),
            ) from exc
        except ValueError as exc:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)
            ) from exc
        replay = bool(thread_row.get("idempotent_replay"))
        payload = TurnSendCreated(
            send_path="new_thread",
            thread=_thread_detail(thread_row),
            turn=build_turn_created(
                prepared,
                turn_id=turn_id,
                thread=thread_row["id"],
                turn_number=turn_number,
                created_at=datetime.fromisoformat(ts),
                from_agent=body.from_agent,
                to_agent=body.to,
                subject=body.subject,
                from_agent_id=stored_fa_id,
                warning=fa_warning,
            ),
            sidecar_uri=prepared.sidecar_uri,
            sidecar_sha256=prepared.sidecar_sha256,
            auto_spilled=prepared.auto_spilled or None,
            inline_chars=prepared.inline_chars,
            idempotent_replay=replay,
        )
        if replay:
            content = payload.model_dump(mode="json")
            content["idempotent_replay"] = True
            thread_dump = content.get("thread")
            if isinstance(thread_dump, dict):
                thread_dump["idempotent_replay"] = True
            return JSONResponse(status_code=status.HTTP_200_OK, content=content)
        return payload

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

    thread_id = await asyncio.to_thread(normalize_thread_id, body.thread)
    await asyncio.to_thread(
        _maybe_auto_bind_lane_on_send, body=body, thread_id=thread_id
    )
    thread_tags = await asyncio.to_thread(load_thread_tags, thread_id)
    citation_refusal = await asyncio.to_thread(
        check_send_citation_gate,
        thread_id=thread_id,
        from_agent=body.from_agent,
        subject=body.subject,
        body=body.body,
        fence_id=body.fence_id,
    )
    if citation_refusal is not None:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=citation_refusal,
        )
    from ...seat_registration_gate import (
        apply_standing_bind,
        seat_registration_refusal,
    )

    standing_refusal = await asyncio.to_thread(
        apply_standing_bind,
        thread_id=thread_id,
        from_agent=body.from_agent,
        body=body.body,
        tags=thread_tags,
    )
    if standing_refusal is not None:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=standing_refusal,
        )
    thread_tags = await asyncio.to_thread(load_thread_tags, thread_id)
    seat_refusal = await asyncio.to_thread(
        seat_registration_refusal,
        thread_id=thread_id,
        from_agent=body.from_agent,
        subject=body.subject,
        body=body.body,
        tags=thread_tags,
    )
    if seat_refusal is not None:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=seat_refusal,
        )
    from ...house_route_control import assert_house_route_control

    try:
        prior_turn = await asyncio.to_thread(get_latest_turn, thread_id)
    except Exception:
        from universal_logging import get_logger

        get_logger(__name__).warning(
            "get_latest_turn failed: thread=%s",
            thread_id,
            exc_info=True,
        )
        prior_turn = None
    await asyncio.to_thread(
        assert_house_route_control,
        thread_id=thread_id,
        from_agent=body.from_agent,
        to_agent=body.to,
        subject=body.subject,
        body=body.body,
        tags=thread_tags,
        prior_turn=prior_turn,
    )
    from ...house_paste_lane_gate import assert_house_paste_lane_gate

    await asyncio.to_thread(
        assert_house_paste_lane_gate,
        thread_id=thread_id,
        from_agent=body.from_agent,
        subject=body.subject,
        body=body.body,
        tags=thread_tags,
        prior_turn=prior_turn,
    )
    storage_supersedes, echo_turn_number, echo_turn_id = await asyncio.to_thread(
        _resolve_send_supersedes,
        thread_id=thread_id,
        subject=body.subject,
        thread_tags=thread_tags,
        turn_number=body.supersedes_turn,
        turn_id_alias=body.supersedes_turn_id,
    )
    from ...turns_models import prepare_from_agent_id

    stored_from_agent_id, from_agent_warning = prepare_from_agent_id(body.from_agent_id)
    try:
        prepared = await asyncio.to_thread(
            prepare_body_for_insert,
            thread=thread_id,
            subject=body.subject,
            body=body.body,
            from_agent=body.from_agent,
            allow_long_body=body.allow_long_body,
            thread_tags=thread_tags,
            supersedes_turn=echo_turn_number,
        )
    except Exception as exc:
        _raise_spill_http(exc, thread_id=thread_id)
        raise  # pragma: no cover — _raise_spill_http always raises
    from ...notice_closeout_dedupe import (
        find_duplicate_notice_closeout,
        turn_created_from_row,
    )

    async def _continue_idempotent_replay_from_row(
        row: dict[str, Any],
    ) -> JSONResponse:
        turn_thread = str(row["thread"])
        thread_row = await asyncio.to_thread(get_thread, turn_thread)
        if thread_row is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Thread {turn_thread} not found",
            )
        payload = TurnSendCreated(
            send_path="continue",
            thread=_thread_detail(thread_row),
            turn=turn_created_from_row(row),
            idempotent_replay=True,
        )
        content = payload.model_dump(mode="json")
        content["idempotent_replay"] = True
        thread_dump = content.get("thread")
        if isinstance(thread_dump, dict):
            thread_dump["idempotent_replay"] = True
        return JSONResponse(status_code=status.HTTP_200_OK, content=content)

    if body.idempotency_key is None:
        duplicate = await asyncio.to_thread(
            find_duplicate_notice_closeout,
            thread_id,
            from_agent=body.from_agent,
            subject=body.subject,
            body=prepared.body,
        )
        if duplicate is not None:
            return await _continue_idempotent_replay_from_row(duplicate)
    if body.tags:
        try:
            await asyncio.to_thread(
                honor_continue_send_tags,
                thread_id=thread_id,
                tags=body.tags,
                enroll_charter_runner=body.enroll_charter_runner,
            )
        except (EnrollmentTagError, ThreadClassificationError) as exc:
            _raise_enrollment_denied(exc)
            raise
        thread_tags = await asyncio.to_thread(load_thread_tags, thread_id)
    try:
        (
            thread_row,
            turn_id,
            ts,
            turn_number,
            marked_read,
            claimed_existing,
        ) = await asyncio.to_thread(
            create_turn,
            thread_id=thread_id,
            from_agent=body.from_agent,
            to_agent=body.to,
            subject=body.subject,
            body=prepared.body,
            status=body.status,
            after_turn=body.after_turn,
            supersedes_turn=storage_supersedes,
            attachments=att_dicts,
            close=body.close,
            mark_read=body.mark_read,
            attested_by=body.attested_by,
            user_agent=body.user_agent,
            from_agent_id=stored_from_agent_id,
            send_idempotency_key=body.idempotency_key,
        )
        if claimed_existing:
            from ...db.connection import connect
            from ...db.send_idempotency import turn_row_by_id
            from ...notice_closeout_dedupe import (
                notice_closeout_key_for_send,
                turn_created_from_row,
            )

            if body.idempotency_key is not None:

                def _idem_turn_row() -> dict[str, object] | None:
                    with connect() as conn:
                        return turn_row_by_id(conn, turn_id)

                idem_row = await asyncio.to_thread(_idem_turn_row)
                if idem_row is not None:
                    return await _continue_idempotent_replay_from_row(idem_row)

            from ...db.turns import get_turn_by_notice_closeout_key

            closeout_key = notice_closeout_key_for_send(
                from_agent=body.from_agent,
                subject=body.subject,
                body=prepared.body,
            )
            duplicate_row = None
            if closeout_key is not None:
                duplicate_row = await asyncio.to_thread(
                    get_turn_by_notice_closeout_key,
                    thread=thread_id,
                    from_agent=body.from_agent,
                    notice_closeout_key=closeout_key,
                )
            if duplicate_row is not None:
                return await _continue_idempotent_replay_from_row(duplicate_row)
    except UnreadTurnsExist as e:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=e.to_detail(),
        )
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail={"error": str(exc), "reason": "supersedes_turn_invalid"},
        ) from exc
    except KeyError:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Thread {thread_id} not found",
        )
    try:
        from agent_bus_store.open_children import mark_harvested_closeouts

        await asyncio.to_thread(
            mark_harvested_closeouts,
            parent_thread_id=thread_id,
            body=body.body,
            from_agent=body.from_agent,
        )
    except Exception:
        from universal_logging import get_logger

        get_logger(__name__).warning(
            "mark_harvested_closeouts failed: thread=%s",
            thread_id,
            exc_info=True,
        )
    try:
        from ...operator_observability_hooks import (
            after_turn_created,
            schedule_producer1_dispatch_from_result,
        )

        producer1_result = await asyncio.to_thread(
            after_turn_created,
            thread_id=thread_id,
            to_agent=body.to,
            from_agent=body.from_agent,
            subject=body.subject,
            turn_number=turn_number,
            user_agent=body.user_agent,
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
            "owed_wake after send create failed: thread=%s turn=%s",
            thread_id,
            turn_number,
            exc_info=True,
        )
    thread_row = await asyncio.to_thread(get_thread, thread_id) or thread_row
    turn_created = build_turn_created(
        prepared,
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
    if body.fence_id:
        await asyncio.to_thread(
            release_on_clean_send,
            fence_id=body.fence_id,
            release_turn=turn_number,
        )
    thread_row = await asyncio.to_thread(get_thread, thread_id) or thread_row
    return TurnSendCreated(
        send_path="continue",
        thread=_thread_detail(thread_row),
        turn=turn_created,
        marked_read=marked_read,
        sidecar_uri=prepared.sidecar_uri,
        sidecar_sha256=prepared.sidecar_sha256,
        auto_spilled=prepared.auto_spilled or None,
        inline_chars=prepared.inline_chars,
    )
