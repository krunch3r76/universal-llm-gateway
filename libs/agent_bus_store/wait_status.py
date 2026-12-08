"""Wait status derivation for the handoff result-handle wait endpoint.

Pure functions over (thread_row, turns) — no I/O, no MCP. The thread store is
the single source of truth for thread state; this module only interprets it.

Honest-status contract (decision: ship C; gpt-5.5 review): we do NOT derive
``awaiting_push`` from ``read_at`` — a cooperative client-side mark_read cannot
back a correctness-bearing state machine (thread-1230 falsifier: pointer
read_at stayed null while the web seat actively processed). Push-vs-processing
distinction, if ever needed, is a server-owned ack (Phase 4), not recipient
read state.

The quiet-wait token is ``no_new_turn``: the store has no turn after
``after_turn``. That is not "literally no reply yet" — an admit turn is a
turn. A third observable, ``predicate_unmet``, reports a *store-owned* fact:
turns exist after ``after_turn`` but the caller's completion predicate is
still false. Collapsing those into a no-reply word answers "has anyone
replied?" with a confident no while an admit turn already exists
(arc 7182 / thread 7197). No compatibility alias for the retired word.

``thread_closed`` completion gates on ThreadStatus.CLOSED (the ThreadDetail
``status`` column), NEVER on any turn's TurnStatus — a closed thread can still
contain turns whose per-turn status is ``open``
(decision:agent-bus-turnstatus-not-completion-signal).
"""

from __future__ import annotations

import re
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any, Literal, TypedDict

from agent_seat.registry import normalize_bus_address
from bus_watch.admit_waiter import coord_admit_subject_matches
from chat_harvest.chrome import (
    is_failed_relay_envelope_subject,
    substantive_reply_body,
)

from .close_on_read import CLOSE_ON_READ_TAG
from .cursor_sdk_dispatch_turn import (
    is_cursor_sdk_advisory_subject,
    is_cursor_sdk_dispatch_subject,
    is_cursor_sdk_dispatch_terminal_subject,
)
from .disposition import first_line_is_disposition_type, resolve_bus_lifecycle
from .producer_projection import classify_producer_link
from .turns_models import ThreadStatus

__all__ = [
    "Completion",
    "CompletionMode",
    "DEAD_WAIT_DETAIL",
    "DEAD_WAIT_ERROR",
    "STATUS_COMPLETION_MODES",
    "WaitStatus",
    "build_suggested_next",
    "classify_producer_link",
    "derive_status",
    "is_complete",
    "reply_predicate_satisfied",
    "wait_predicate_satisfied",
    "qualifying_reply_for_wait",
    "is_dead_wait_no_auto_producer",
    "is_disposition_one_correction",
    "qualifying_proof_reply",
    "qualifying_reply",
    "qualifying_status_turn",
]

WaitStatus = Literal["no_new_turn", "predicate_unmet", "complete", "producer_terminal"]

# Terminal Auto-orchestrator status tokens (agent_bus.request completion).
STATUS_COMPLETION_MODES: frozenset[str] = frozenset(
    {
        "status:done",
        "status:failed",
        "status:needs-attended",
        "status:superseded",
    }
)
CompletionMode = Literal[
    "first_reply_from",
    "proof_reply_from",
    "thread_closed",
    "status:done",
    "status:failed",
    "status:needs-attended",
    "status:superseded",
]


class Completion(TypedDict, total=False):
    """Caller completion spec. ``mode`` selects the predicate."""

    mode: CompletionMode
    from_agent: str  # required when mode == first_reply_from | proof_reply_from


_STATUS_SUBJECT_PREFIX = re.compile(
    r"^status:(done|failed|needs-attended|superseded)\b"
)


def _turn_carries_status_token(turn: dict[str, Any], token: str) -> bool:
    """True when subject starts with ``status:…`` on a token boundary."""
    if token not in STATUS_COMPLETION_MODES:
        return False
    subject = str(turn.get("subject") or "")
    match = _STATUS_SUBJECT_PREFIX.match(subject)
    return match is not None and f"status:{match.group(1)}" == token


def qualifying_status_turn(
    turns: list[dict[str, Any]],
    *,
    after_turn: int,
    status_token: str,
) -> dict[str, Any] | None:
    """First turn after ``after_turn`` whose subject prefix carries ``status_token``.

    Non-terminal statuses never qualify. Body prose mentioning a token does not
    satisfy — only a constrained subject prefix (arc 7233 / hop-terminal liveness).
    """
    if status_token not in STATUS_COMPLETION_MODES:
        return None
    for t in sorted(turns, key=lambda r: r["turn_number"]):
        if t["turn_number"] <= after_turn:
            continue
        if _turn_carries_status_token(t, status_token):
            return t
    return None


DEAD_WAIT_ERROR = "dead_wait_no_auto_producer"
DEAD_WAIT_DETAIL = (
    "DISPOSITION one-correction does not enqueue cursor-auto. "
    "Re-issue amendment as agent_bus.request (TYPE: DIRECTIVE, density=sparse) "
    "and wait completion=status:done on the returned poll_hint."
)


def is_disposition_one_correction(turn: dict[str, Any] | None) -> bool:
    """True when turn body is TYPE: DISPOSITION with verdict one correction."""
    if turn is None:
        return False
    body = str(turn.get("body") or "").strip()
    if not body:
        return False
    lines = [ln.strip() for ln in body.splitlines() if ln.strip()]
    if not lines or not first_line_is_disposition_type(lines[0]):
        return False
    for ln in lines[1:6]:
        low = ln.lower()
        if low.startswith("verdict:") and "one correction" in low:
            return True
    return False


def is_dead_wait_no_auto_producer(
    turns: list[dict[str, Any]],
    *,
    after_turn: int,
    completion: Completion,
) -> bool:
    """DISPOSITION one-correction + wait(from_agent=cursor) with no reply yet.

    Plain send does not enqueue lane:cursor-auto; that wait has no producer
    (operator-proxy dead-wait / friction 26253). cursor-auto and cursor-sdk
    waits are not this class.
    """
    if completion.get("mode", "first_reply_from") != "first_reply_from":
        return False
    from_agent = completion.get("from_agent")
    if not from_agent:
        return False
    if normalize_bus_address(from_agent) != "cursor":
        return False
    if qualifying_reply(turns, after_turn=after_turn, from_agent=from_agent):
        return False
    pointer = next((t for t in turns if t["turn_number"] == after_turn), None)
    return is_disposition_one_correction(pointer)


def qualifying_reply(
    turns: list[dict[str, Any]],
    *,
    after_turn: int,
    from_agent: str | None,
    accept: Callable[[dict[str, Any]], bool] | None = None,
) -> dict[str, Any] | None:
    """First turn after ``after_turn`` authored by ``from_agent`` (any, if None).

    ``accept``, when set, skips turns it rejects. A progress post is not the
    closeout; proof waits for a later turn that passes.

    Author match is alias-aware: both the stored ``from_agent`` and the expected
    value are normalized through the seat registry, so a reply posted under a
    legacy alias (``cursor``) matches a hint naming the canonical seat
    (``claude-cursor``) and vice versa — mirroring the alias-aware inbox filter
    (``recipients.expand_recipient_slugs``).
    """
    expected = normalize_bus_address(from_agent) if from_agent is not None else None
    for t in sorted(turns, key=lambda r: r["turn_number"]):
        if t["turn_number"] <= after_turn:
            continue
        author = normalize_bus_address(t["from_agent"])
        if expected is not None and author != expected:
            continue
        # GIW park/resume posts are from cursor-sdk and have a real body, so
        # first_reply_from and proof_reply_from both used to complete on them
        # and the watcher exited while the execution was still in flight.
        if author == "cursor-sdk" and is_cursor_sdk_advisory_subject(
            str(t.get("subject") or "")
        ):
            continue
        if accept is not None and not accept(t):
            continue
        return t
    return None


def _is_proof_turn(turn: dict[str, Any]) -> bool:
    """True when this turn is the closeout, not a progress or failed envelope."""
    if is_failed_relay_envelope_subject(str(turn.get("subject") or "")):
        return False
    return bool(substantive_reply_body(str(turn.get("body") or "")))


def qualifying_proof_reply(
    turns: list[dict[str, Any]],
    *,
    after_turn: int,
    from_agent: str | None,
) -> dict[str, Any] | None:
    """First later turn whose body is substantive after chrome strip.

    Skips CDP FAILED/UNVERIFIED envelopes and chrome-only progress posts
    ("Ran a command, loaded tools"). Those turns are not the closeout.
    """
    return qualifying_reply(
        turns,
        after_turn=after_turn,
        from_agent=from_agent,
        accept=_is_proof_turn,
    )


def build_suggested_next(
    thread_row: dict[str, Any],
    *,
    complete: bool,
    completion: Completion,
    qualifying_reply_turn: int | None,
    after_turn: int,
    turns: list[dict[str, Any]] | None = None,
) -> dict[str, Any] | None:
    """Advisory payload after ``first_reply_from`` — consult *bus turn* landed.

    ``complete`` here means a new turn from the consult seat exists (usually a
    short pointer to a sidecar), NOT that findings are applied or the handoff
    arc is finished. Wording avoids overloaded "reply" (turn 1 is the packet
    pointer from dispatch; turn 2+ is the consult deliverable).

    Lifecycle branches (F5):
    - Ephemeral or already-closed: no manual-close guidance (auto-close path).
    - Persistent + ``dispatch:close_on_read`` + unread result turn: mark-read only.
    - Persistent without close-on-read (or caller-owned): manual close advised.
    """
    if not complete or thread_row["status"] == ThreadStatus.CLOSED:
        return None
    mode = completion.get("mode", "first_reply_from")
    if mode not in {"first_reply_from", "proof_reply_from"}:
        return None
    if qualifying_reply_turn is None:
        return None

    tags = thread_row.get("tags") or []
    lifecycle = resolve_bus_lifecycle(tags)
    if lifecycle == "ephemeral":
        return None

    effective_turns = turns or []
    result_turn = next(
        (t for t in effective_turns if t["turn_number"] == qualifying_reply_turn),
        None,
    )
    result_unread = result_turn is not None and result_turn.get("read_at") is None

    base = {
        "phase": "consult_turn_posted",
        "pointer_turn": after_turn,
        "consult_turn": qualifying_reply_turn,
    }

    if CLOSE_ON_READ_TAG in tags and result_unread:
        return {
            **base,
            "message": (
                f"Consult posted agent-bus turn {qualifying_reply_turn} "
                f"(turn {after_turn} was the packet pointer only). "
                "Mark that turn read to auto-close this persistent dispatch thread."
            ),
            "steps": [
                {
                    "action": "mark_result_read",
                    "tool": "agent_bus",
                    "op": "mark_read",
                    "note": (
                        f"Mark turn {qualifying_reply_turn} read — "
                        "persistent dispatch closes on read."
                    ),
                },
                {
                    "action": "fetch_consult_turn",
                    "tool": "agent_bus",
                    "op": "get",
                    "note": (
                        f"get turn_number={qualifying_reply_turn}, "
                        'projection="full" — body is often a sidecar pointer.'
                    ),
                },
                {
                    "action": "apply_findings",
                    "tool": "fs",
                    "note": "Load workspace/cortex artifact referenced on the bus.",
                },
            ],
        }

    if CLOSE_ON_READ_TAG in tags and not result_unread:
        return None

    return {
        **base,
        "message": (
            f"Consult posted agent-bus turn {qualifying_reply_turn} "
            f"(turn {after_turn} was the packet pointer only). "
            "Read that turn or its sidecar path, apply agreed edits, then "
            "agent_bus(close). A bus turn is not arc completion."
        ),
        "steps": [
            {
                "action": "fetch_consult_turn",
                "tool": "agent_bus",
                "op": "get",
                "note": (
                    f"get turn_number={qualifying_reply_turn}, "
                    'projection="full" — body is often a sidecar pointer.'
                ),
            },
            {
                "action": "apply_findings",
                "tool": "fs",
                "note": "Load workspace/cortex artifact referenced on the bus.",
            },
            {
                "action": "close_handoff_thread",
                "tool": "agent_bus",
                "op": "close",
                "note": "Mandatory when nothing remains open on the bus arc.",
            },
        ],
    }


def _is_cdp_generate_admit_subject(subject: str) -> bool:
    """Stargate on-behalf admit chrome — not the pinned producer's closeout."""
    return str(subject or "").lower().startswith("cdp generate")


def _is_pinned_interim_producer_turn(turn: dict[str, Any]) -> bool:
    """Turns that may appear while a pinned producer is still running (a:39199)."""
    subject = str(turn.get("subject") or "")
    if coord_admit_subject_matches(subject):
        return True
    if _is_cdp_generate_admit_subject(subject):
        return True
    author = normalize_bus_address(str(turn.get("from_agent") or ""))
    if author == "cursor-sdk" and is_cursor_sdk_dispatch_subject(subject):
        return not is_cursor_sdk_dispatch_terminal_subject(subject)
    return False


_MIN_EXECUTION_SUBJECT_PREFIX = 8
_REPLY_BLOCKED_PRODUCER_STATES = frozenset({"in_flight", "unknown"})


def _turn_names_execution(turn: dict[str, Any], execution_id: str) -> bool:
    """True when the turn subject or body names ``execution_id`` (full or prefix)."""
    ident = str(execution_id or "").strip()
    if not ident:
        return False
    blob = f"{turn.get('subject') or ''}\n{turn.get('body') or ''}"
    if ident in blob:
        return True
    return _subject_names_execution(turn, ident)


def _link_admit_turn(turns: list[dict[str, Any]], execution_id: str) -> int | None:
    """First turn that binds this dispatch link, using thread turns only."""
    for turn in sorted(turns, key=lambda row: row["turn_number"]):
        if _turn_names_execution(turn, execution_id):
            return int(turn["turn_number"])
    return None


def _link_scoped_to_unpinned_wait(
    *,
    execution_id: str,
    after_turn: int,
    turns: list[dict[str, Any]],
    dispatch_links: list[dict[str, Any]] | None,
) -> bool:
    """True when the link was first named on or after the wait pointer turn.

    Placement uses the first turn that names the execution. If none,
    ``linked_at`` on the dispatch link row is compared to the pointer turn's
    ``created_at`` when both exist.
    """
    admit = _link_admit_turn(turns, execution_id)
    if admit is not None:
        return admit >= after_turn
    link = next(
        (
            row
            for row in (dispatch_links or [])
            if row.get("execution_id") == execution_id
        ),
        None,
    )
    if link is None:
        return False
    pointer = next((t for t in turns if t["turn_number"] == after_turn), None)
    linked_raw = link.get("linked_at")
    pointer_raw = pointer.get("created_at") if pointer else None
    if not linked_raw or not pointer_raw:
        return False
    linked_ts = _parse_link_timestamp(linked_raw)
    pointer_ts = _parse_link_timestamp(pointer_raw)
    if linked_ts is None or pointer_ts is None:
        return False
    return linked_ts >= pointer_ts


def _earlier_link_holds_unpinned_wait(producer_row: dict[str, Any]) -> bool:
    """Whether a pre-pointer dispatch link still blocks an unpinned reply wait.

    Uses the same producer projection the pinned path reads (``thread_dispatch_links``
    row + optional reader witness). Terminal link rows and ``stream_dead_no_terminal``
    do not hold. Indeterminate ``unknown`` (probe defer, missing signal) holds on the
    safe side.
    """
    state = producer_row.get("state")
    if state == "terminal":
        return False
    if (
        state == "unknown"
        and producer_row.get("liveness_reason") == "stream_dead_no_terminal"
    ):
        return False
    return state in _REPLY_BLOCKED_PRODUCER_STATES


def _link_holds_unpinned_wait(
    *,
    execution_id: str,
    after_turn: int,
    turns: list[dict[str, Any]],
    dispatch_links: list[dict[str, Any]] | None,
    producer_row: dict[str, Any] | None = None,
) -> bool:
    """Unpinned reply waits honor live producers on scoped and earlier links.

    Links first named on or after ``after_turn`` hold while the producer blocks.
    Earlier links on a reused thread hold under the same rule unless the liveness
    record already reports terminal or dead.
    """
    if _link_scoped_to_unpinned_wait(
        execution_id=execution_id,
        after_turn=after_turn,
        turns=turns,
        dispatch_links=dispatch_links,
    ):
        return True
    if producer_row is None:
        return True
    return _earlier_link_holds_unpinned_wait(producer_row)


def _parse_link_timestamp(raw: Any) -> datetime | None:
    if not raw:
        return None
    try:
        ts = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
    except ValueError:
        return None
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=UTC)
    return ts


def _subject_names_execution(turn: dict[str, Any], execution_id: str) -> bool:
    """True when the turn subject carries the execution id's leading hex prefix.

    CDP replies render as ``cdp reply — 0c13ed79`` (eight hex chars). That
    prefix is the match used while a pinned producer is still ``in_flight``.
    """
    ident = str(execution_id or "").strip().lower()
    if len(ident) < _MIN_EXECUTION_SUBJECT_PREFIX:
        return False
    subject = str(turn.get("subject") or "").lower()
    return ident[:_MIN_EXECUTION_SUBJECT_PREFIX] in subject


def qualifying_reply_for_wait(
    turns: list[dict[str, Any]],
    *,
    after_turn: int,
    completion: Completion,
    execution_id: str | None = None,
    producer: dict[str, Any] | None = None,
    dispatch_links: list[dict[str, Any]] | None = None,
) -> dict[str, Any] | None:
    """Qualifying turn for wait snapshots, honoring pinned producer liveness."""
    mode = completion.get("mode", "first_reply_from")
    from_agent = completion.get("from_agent")
    producer_state = (producer or {}).get("state")
    pinned = bool(execution_id)
    dispatch_tied = not pinned and bool(dispatch_links)

    # Pinned reply waits stay blocked while the producer reads running (inc 3).
    if (
        pinned
        and producer_state in _REPLY_BLOCKED_PRODUCER_STATES
        and mode in {"first_reply_from", "proof_reply_from"}
    ):
        return None

    # Pinned and dispatch-tied reply waits skip interim producer chrome. Unpinned
    # waits on dispatch-linked threads use the same filter so admit chrome cannot
    # read as closeout (inc 3).
    if (pinned or dispatch_tied) and mode in {"first_reply_from", "proof_reply_from"}:
        if mode == "proof_reply_from":

            def _accept_proof(turn: dict[str, Any]) -> bool:
                return not _is_pinned_interim_producer_turn(turn) and _is_proof_turn(
                    turn
                )

            return qualifying_reply(
                turns,
                after_turn=after_turn,
                from_agent=from_agent,
                accept=_accept_proof,
            )
        return qualifying_reply(
            turns,
            after_turn=after_turn,
            from_agent=from_agent,
            accept=lambda t: not _is_pinned_interim_producer_turn(t),
        )

    if mode in STATUS_COMPLETION_MODES:
        return qualifying_status_turn(
            turns, after_turn=after_turn, status_token=str(mode)
        )
    if mode == "proof_reply_from":
        return qualifying_proof_reply(
            turns, after_turn=after_turn, from_agent=from_agent
        )
    return qualifying_reply(turns, after_turn=after_turn, from_agent=from_agent)


def reply_predicate_satisfied(
    thread_row: dict[str, Any],
    turns: list[dict[str, Any]],
    *,
    after_turn: int,
    completion: Completion,
    execution_id: str | None = None,
    producer: dict[str, Any] | None = None,
    dispatch_links: list[dict[str, Any]] | None = None,
) -> bool:
    """True when the caller's completion predicate holds on thread turns alone."""
    mode = completion.get("mode", "first_reply_from")
    if mode == "thread_closed":
        return thread_row["status"] == ThreadStatus.CLOSED
    if mode in STATUS_COMPLETION_MODES:
        return (
            qualifying_status_turn(turns, after_turn=after_turn, status_token=str(mode))
            is not None
        )
    return (
        qualifying_reply_for_wait(
            turns,
            after_turn=after_turn,
            completion=completion,
            execution_id=execution_id,
            producer=producer,
            dispatch_links=dispatch_links,
        )
        is not None
    )


def _producer_blocks_wait_complete(
    *,
    execution_id: str | None,
    producer: dict[str, Any] | None,
    producers: list[dict[str, Any]] | None,
    dispatch_links: list[dict[str, Any]] | None,
    mode: str,
    after_turn: int,
    turns: list[dict[str, Any]],
) -> bool:
    """Reply-only completions wait for a terminal (or unlinked) dispatch producer."""
    if mode not in {"first_reply_from", "proof_reply_from"}:
        return False
    if execution_id:
        return (producer or {}).get("state") in _REPLY_BLOCKED_PRODUCER_STATES
    if not dispatch_links:
        return False
    for row in producers or []:
        if row.get("state") not in _REPLY_BLOCKED_PRODUCER_STATES:
            continue
        eid = row.get("execution_id")
        if not eid:
            continue
        if _link_holds_unpinned_wait(
            execution_id=str(eid),
            after_turn=after_turn,
            turns=turns,
            dispatch_links=dispatch_links,
            producer_row=row,
        ):
            return True
    return False


def wait_predicate_satisfied(
    thread_row: dict[str, Any],
    turns: list[dict[str, Any]],
    *,
    after_turn: int,
    completion: Completion,
    execution_id: str | None = None,
    producer: dict[str, Any] | None = None,
    producers: list[dict[str, Any]] | None = None,
    dispatch_links: list[dict[str, Any]] | None = None,
) -> bool:
    """True when the wait may report ``complete`` (producer in_flight blocks reply-only)."""
    mode = completion.get("mode", "first_reply_from")
    if not reply_predicate_satisfied(
        thread_row,
        turns,
        after_turn=after_turn,
        completion=completion,
        execution_id=execution_id,
        producer=producer,
        dispatch_links=dispatch_links,
    ):
        return False
    return not _producer_blocks_wait_complete(
        execution_id=execution_id,
        producer=producer,
        producers=producers,
        dispatch_links=dispatch_links,
        mode=mode,
        after_turn=after_turn,
        turns=turns,
    )


def is_complete(
    thread_row: dict[str, Any],
    turns: list[dict[str, Any]],
    *,
    after_turn: int,
    completion: Completion,
) -> bool:
    """Evaluate the caller's completion predicate against current state."""
    return wait_predicate_satisfied(
        thread_row,
        turns,
        after_turn=after_turn,
        completion=completion,
    )


def _any_turn_after(turns: list[dict[str, Any]], *, after_turn: int) -> bool:
    """True when the store already has a turn past ``after_turn``."""
    return any(int(t["turn_number"]) > after_turn for t in turns)


def _failed_cdp_generate_link(
    dispatch_links: list[dict[str, Any]] | None,
    execution_id: str | None,
) -> bool:
    """True when the waited-for execution has a terminal failed cdp-generate link."""
    if not execution_id or not dispatch_links:
        return False
    for link in dispatch_links:
        if (
            link.get("execution_id") == execution_id
            and link.get("pipeline_id") == "cdp-generate"
            and link.get("terminal_status") == "failed"
        ):
            return True
    return False


def _completed_link_without_proof(
    dispatch_links: list[dict[str, Any]] | None,
    execution_id: str | None,
) -> bool:
    """Pinned execution completed with no qualifying proof on this thread (a:38447).

    Distinct from M4: SDK ``failed`` must stay ``predicate_unmet`` /
    ``no_new_turn``. Only ``terminal_status=completed`` fail-closes wait.
    """
    if not execution_id or not dispatch_links:
        return False
    for link in dispatch_links:
        if (
            link.get("execution_id") == execution_id
            and link.get("terminal_status") == "completed"
        ):
            return True
    return False


def derive_status(
    thread_row: dict[str, Any],
    turns: list[dict[str, Any]],
    *,
    after_turn: int,
    completion: Completion,
    execution_id: str | None = None,
    dispatch_links: list[dict[str, Any]] | None = None,
    producer: dict[str, Any] | None = None,
    producers: list[dict[str, Any]] | None = None,
) -> WaitStatus:
    """Map thread state to an observable wait status.

    ``complete`` — the caller's completion predicate holds.
    ``no_new_turn`` — predicate unmet and no turn exists after ``after_turn``.
    Not "no reply yet": absence of a later turn, including the admit-turn
    counterexample where a reply-shaped word would lie.
    ``predicate_unmet`` — predicate unmet but at least one later turn exists
    (turn_count already advanced; e.g. ``status:admitted`` while waiting for
    ``status:done``). Never derived from ``read_at``.
    ``producer_terminal`` — pinned producer ended without a qualifying proof
    reply: failed ``cdp-generate``, or any pipeline ``completed`` on the link
    while this thread still has no proof (a:38447).
    """
    if wait_predicate_satisfied(
        thread_row,
        turns,
        after_turn=after_turn,
        completion=completion,
        execution_id=execution_id,
        producer=producer,
        producers=producers,
        dispatch_links=dispatch_links,
    ):
        return "complete"
    mode = completion.get("mode", "first_reply_from")
    links = (
        dispatch_links
        if dispatch_links is not None
        else thread_row.get("dispatch_links")
    )
    if mode == "proof_reply_from" and (
        _failed_cdp_generate_link(links, execution_id)
        or _completed_link_without_proof(links, execution_id)
    ):
        return "producer_terminal"
    if _any_turn_after(turns, after_turn=after_turn):
        return "predicate_unmet"
    return "no_new_turn"
