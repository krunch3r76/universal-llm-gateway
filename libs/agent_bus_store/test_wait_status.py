"""Pure-function tests for handoff wait status derivation."""

from __future__ import annotations

from datetime import UTC, datetime

from chat_harvest.test_chrome import (
    SPECIMEN_346_BODY,
    SPECIMEN_347_BODY,
    SPECIMEN_12887_PROGRESS_BODY,
)

from agent_bus_store.producer_projection import (
    classify_producer_link,
    project_thread_producers,
)
from agent_bus_store.turns_models import ThreadStatus
from agent_bus_store.wait_status import (
    build_suggested_next,
    derive_status,
    is_complete,
    qualifying_proof_reply,
    qualifying_reply_for_wait,
    wait_predicate_satisfied,
)


def _turn(n, frm, read_at=None, status="open", *, subject="", body=""):
    row = {"turn_number": n, "from_agent": frm, "read_at": read_at, "status": status}
    if subject:
        row["subject"] = subject
    if body:
        row["body"] = body
    return row


def test_first_reply_from_incomplete_then_complete():
    thread = {"status": ThreadStatus.ACTIVE}
    turns = [_turn(1, "cursor")]
    comp = {"mode": "first_reply_from", "from_agent": "claude-web"}
    assert not is_complete(thread, turns, after_turn=1, completion=comp)
    turns.append(_turn(2, "claude-web"))
    assert is_complete(thread, turns, after_turn=1, completion=comp)


def test_first_reply_from_matches_new_old_bus_address():
    """Address layer: claude-web hint matches web-anthropic reply and reverse."""
    thread = {"status": ThreadStatus.ACTIVE}
    comp = {"mode": "first_reply_from", "from_agent": "claude-web"}
    turns = [_turn(1, "dispatch"), _turn(2, "web-anthropic")]
    assert is_complete(thread, turns, after_turn=1, completion=comp)
    comp_rev = {"mode": "first_reply_from", "from_agent": "web-anthropic"}
    turns_rev = [_turn(1, "dispatch"), _turn(2, "claude-web")]
    assert is_complete(thread, turns_rev, after_turn=1, completion=comp_rev)


def test_first_reply_from_matches_retired_cdp_seat_alias():
    """Retired bus seat ``cdp`` aliases to endpoint ``web-anthropic``."""
    thread = {"status": ThreadStatus.ACTIVE}
    # Legacy poll_hint from_agent=cdp matches product/on-behalf from=web-anthropic
    comp_legacy = {"mode": "first_reply_from", "from_agent": "cdp"}
    turns = [_turn(1, "cursor"), _turn(2, "web-anthropic")]
    assert is_complete(thread, turns, after_turn=1, completion=comp_legacy)
    # Canonical poll_hint matches legacy on-behalf from=cdp still in flight
    comp = {"mode": "first_reply_from", "from_agent": "web-anthropic"}
    turns_legacy_from = [_turn(1, "cursor"), _turn(2, "cdp")]
    assert is_complete(thread, turns_legacy_from, after_turn=1, completion=comp)


def test_first_reply_from_matches_legacy_alias():
    """thread-1248 regression: hint names canonical seat, reply posts under alias."""
    thread = {"status": ThreadStatus.ACTIVE}
    comp = {"mode": "first_reply_from", "from_agent": "claude-cursor"}
    turns = [_turn(1, "cursor")]
    assert not is_complete(thread, turns, after_turn=1, completion=comp)
    turns.append(_turn(2, "cursor"))
    assert is_complete(thread, turns, after_turn=1, completion=comp)
    comp_legacy = {"mode": "first_reply_from", "from_agent": "cursor"}
    turns_canon = [_turn(1, "cursor"), _turn(2, "claude-cursor")]
    assert is_complete(thread, turns_canon, after_turn=1, completion=comp_legacy)


def test_thread_closed_uses_thread_status_not_turn_status():
    """LANDMINE: closed thread with a lingering OPEN turn still satisfies."""
    thread = {"status": ThreadStatus.CLOSED}
    turns = [_turn(1, "cursor", status="open")]  # turn status open, thread closed
    comp = {"mode": "thread_closed"}
    assert is_complete(thread, turns, after_turn=1, completion=comp)


def test_status_ignores_read_at_when_no_later_turn():
    """C contract: no-reply status ignores pointer read_at; never awaiting_push."""
    thread = {"status": ThreadStatus.ACTIVE}
    comp = {"mode": "first_reply_from", "from_agent": "claude-web"}

    # No reply yet — and crucially, read_at on the pointer is IRRELEVANT to status.
    pending_unread = [_turn(1, "cursor", read_at=None)]
    pending_read = [_turn(1, "cursor", read_at="2026-06-03T12:00:00Z")]
    for turns in (pending_unread, pending_read):
        assert (
            derive_status(thread, turns, after_turn=1, completion=comp) == "no_new_turn"
        )

    # Qualifying reply lands → complete.
    replied = [_turn(1, "cursor"), _turn(2, "claude-web")]
    assert derive_status(thread, replied, after_turn=1, completion=comp) == "complete"


def test_consult_step_gets_reply_turn():
    thread = {"status": ThreadStatus.ACTIVE, "tags": ["bus_lifecycle:persistent"]}
    comp = {"mode": "first_reply_from", "from_agent": "claude-cursor"}
    turns = [_turn(1, "cursor"), _turn(2, "claude-cursor")]
    nudge = build_suggested_next(
        thread,
        complete=True,
        completion=comp,
        qualifying_reply_turn=2,
        after_turn=1,
        turns=turns,
    )
    assert nudge is not None
    consult_steps = [
        s for s in nudge["steps"] if s.get("action") == "fetch_consult_turn"
    ]
    assert consult_steps
    assert consult_steps[0]["op"] == "get"
    assert "2" in consult_steps[0]["note"]


def test_suggested_next_names_consult_turn_not_pointer():
    thread = {"status": ThreadStatus.ACTIVE, "tags": ["bus_lifecycle:persistent"]}
    comp = {"mode": "first_reply_from", "from_agent": "claude-cursor"}
    turns = [_turn(1, "cursor"), _turn(2, "claude-cursor")]
    nudge = build_suggested_next(
        thread,
        complete=True,
        completion=comp,
        qualifying_reply_turn=2,
        after_turn=1,
        turns=turns,
    )
    assert nudge is not None
    assert nudge["consult_turn"] == 2
    assert nudge["pointer_turn"] == 1
    assert "turn 1 was the packet pointer" in nudge["message"]
    assert any(s["action"] == "close_handoff_thread" for s in nudge["steps"])


def test_suggested_next_silent_for_ephemeral():
    thread = {
        "status": ThreadStatus.ACTIVE,
        "tags": ["bus_lifecycle:ephemeral", "type:generate"],
    }
    comp = {"mode": "first_reply_from", "from_agent": "cursor-sdk"}
    turns = [_turn(1, "dispatch"), _turn(2, "cursor-sdk")]
    assert (
        build_suggested_next(
            thread,
            complete=True,
            completion=comp,
            qualifying_reply_turn=2,
            after_turn=1,
            turns=turns,
        )
        is None
    )


def test_suggested_next_mark_read_for_persistent_close_on_read():
    from agent_bus_store.close_on_read import CLOSE_ON_READ_TAG

    thread = {
        "status": ThreadStatus.ACTIVE,
        "tags": [
            "bus_lifecycle:persistent",
            "type:generate",
            CLOSE_ON_READ_TAG,
        ],
    }
    comp = {"mode": "first_reply_from", "from_agent": "cursor-sdk"}
    turns = [_turn(1, "dispatch"), _turn(2, "cursor-sdk", read_at=None)]
    nudge = build_suggested_next(
        thread,
        complete=True,
        completion=comp,
        qualifying_reply_turn=2,
        after_turn=1,
        turns=turns,
    )
    assert nudge is not None
    assert any(s["action"] == "mark_result_read" for s in nudge["steps"])
    assert not any(s["action"] == "close_handoff_thread" for s in nudge["steps"])


def test_suggested_next_silent_after_close_on_read_result_consumed():
    from agent_bus_store.close_on_read import CLOSE_ON_READ_TAG

    thread = {
        "status": ThreadStatus.ACTIVE,
        "tags": [
            "bus_lifecycle:persistent",
            "type:generate",
            CLOSE_ON_READ_TAG,
        ],
    }
    comp = {"mode": "first_reply_from", "from_agent": "cursor-sdk"}
    turns = [
        _turn(1, "dispatch"),
        _turn(2, "cursor-sdk", read_at="2026-06-03T12:00:00Z"),
    ]
    assert (
        build_suggested_next(
            thread,
            complete=True,
            completion=comp,
            qualifying_reply_turn=2,
            after_turn=1,
            turns=turns,
        )
        is None
    )


def test_cursor_sdk_reply_seat_matches_poll_hint_not_scoped_recipient():
    """T2: poll_hint names family seat; scoped dispatch address is not a reply author."""
    thread = {"status": ThreadStatus.ACTIVE}
    comp = {"mode": "first_reply_from", "from_agent": "cursor-sdk"}
    turns = [_turn(1, "dispatch"), _turn(2, "cursor-sdk")]
    assert is_complete(thread, turns, after_turn=1, completion=comp)
    scoped = [_turn(1, "dispatch"), _turn(2, "cursor-sdk:dispatch:exec-1")]
    assert not is_complete(thread, scoped, after_turn=1, completion=comp)


def test_no_awaiting_push_status_exists():
    """Regression guard: the read_at-derived push states must NOT be emittable."""
    from typing import get_args

    from agent_bus_store.wait_status import WaitStatus

    assert set(get_args(WaitStatus)) == {
        "no_new_turn",
        "predicate_unmet",
        "complete",
        "producer_terminal",
    }
    assert "awaiting_push" not in get_args(WaitStatus)


def _disposition_turn(n: int, *, verdict: str) -> dict:
    return {
        "turn_number": n,
        "from_agent": "web-anthropic",
        "body": f"TYPE: DISPOSITION\nverdict: {verdict}\n\n## notes\n...",
        "read_at": None,
        "status": "open",
    }


def test_dead_wait_one_correction_waiting_for_cursor():
    from agent_bus_store.wait_status import is_dead_wait_no_auto_producer

    turns = [_disposition_turn(20, verdict="one correction")]
    comp = {"mode": "first_reply_from", "from_agent": "cursor"}
    assert is_dead_wait_no_auto_producer(turns, after_turn=20, completion=comp)
    # alias that normalizes to cursor
    assert is_dead_wait_no_auto_producer(
        turns,
        after_turn=20,
        completion={"mode": "first_reply_from", "from_agent": "claude-cursor"},
    )


def test_dead_wait_not_for_ratify_or_status_done_or_cursor_auto():
    from agent_bus_store.wait_status import is_dead_wait_no_auto_producer

    turns = [_disposition_turn(20, verdict="ratify")]
    assert not is_dead_wait_no_auto_producer(
        turns,
        after_turn=20,
        completion={"mode": "first_reply_from", "from_agent": "cursor"},
    )
    one = [_disposition_turn(20, verdict="one correction")]
    assert not is_dead_wait_no_auto_producer(
        one,
        after_turn=20,
        completion={"mode": "status:done"},
    )
    assert not is_dead_wait_no_auto_producer(
        one,
        after_turn=20,
        completion={"mode": "first_reply_from", "from_agent": "cursor-auto"},
    )


def test_dead_wait_clears_when_cursor_already_replied():
    from agent_bus_store.wait_status import is_dead_wait_no_auto_producer

    turns = [
        _disposition_turn(20, verdict="one correction"),
        {
            "turn_number": 21,
            "from_agent": "cursor",
            "body": "TYPE: CLOSEOUT\nstatus: complete\n",
            "read_at": None,
            "status": "open",
        },
    ]
    assert not is_dead_wait_no_auto_producer(
        turns,
        after_turn=20,
        completion={"mode": "first_reply_from", "from_agent": "cursor"},
    )


def test_proof_reply_from_specimen_346_predicate_unmet():
    """#346 — chrome-only CDP envelope must not complete proof_reply_from."""
    thread = {"status": ThreadStatus.ACTIVE}
    comp = {"mode": "proof_reply_from", "from_agent": "web-anthropic"}
    turns = [
        _turn(1, "cursor"),
        _turn(
            2,
            "web-anthropic",
            subject="cdp reply — a76a67d3",
            body=SPECIMEN_346_BODY,
        ),
    ]
    assert not is_complete(thread, turns, after_turn=1, completion=comp)
    assert (
        qualifying_proof_reply(turns, after_turn=1, from_agent="web-anthropic") is None
    )
    assert (
        derive_status(thread, turns, after_turn=1, completion=comp) == "predicate_unmet"
    )


def test_proof_reply_from_specimen_347_complete():
    """#347 — substantive prose after envelope completes proof_reply_from."""
    thread = {"status": ThreadStatus.ACTIVE}
    comp = {"mode": "proof_reply_from", "from_agent": "web-anthropic"}
    turns = [
        _turn(1, "cursor"),
        _turn(
            2,
            "web-anthropic",
            subject="cdp reply — b87b78e4",
            body=SPECIMEN_347_BODY,
        ),
    ]
    assert is_complete(thread, turns, after_turn=1, completion=comp)
    reply = qualifying_proof_reply(turns, after_turn=1, from_agent="web-anthropic")
    assert reply is not None
    assert reply["turn_number"] == 2
    assert derive_status(thread, turns, after_turn=1, completion=comp) == "complete"


def test_proof_reply_skips_progress_turn_for_later_substantive():
    """A tool-badge turn is not the closeout; the next substantive reply is."""
    thread = {"status": ThreadStatus.ACTIVE}
    comp = {"mode": "proof_reply_from", "from_agent": "web-anthropic"}
    turns = [
        _turn(1, "cursor"),
        _turn(
            2,
            "web-anthropic",
            subject="cdp reply — 260e806d",
            body=SPECIMEN_12887_PROGRESS_BODY,
        ),
        _turn(
            3,
            "web-anthropic",
            subject="cdp reply — 260e806d",
            body=SPECIMEN_347_BODY,
        ),
    ]
    assert not is_complete(
        thread,
        turns[:2],
        after_turn=1,
        completion=comp,
    )
    reply = qualifying_proof_reply(turns, after_turn=1, from_agent="web-anthropic")
    assert reply is not None
    assert reply["turn_number"] == 3
    assert derive_status(thread, turns, after_turn=1, completion=comp) == "complete"


def test_proof_reply_from_failed_envelope_predicate_unmet():
    """FAILED CDP envelope subject never satisfies proof_reply_from."""
    thread = {"status": ThreadStatus.ACTIVE}
    comp = {"mode": "proof_reply_from", "from_agent": "web-anthropic"}
    turns = [
        _turn(1, "cursor"),
        _turn(
            2,
            "web-anthropic",
            subject="cdp FAILED — deadbeef",
            body=SPECIMEN_347_BODY,
        ),
    ]
    assert not is_complete(thread, turns, after_turn=1, completion=comp)
    assert (
        derive_status(thread, turns, after_turn=1, completion=comp) == "predicate_unmet"
    )


def test_proof_reply_from_failed_link_producer_terminal():
    """Failed cdp-generate dispatch link yields producer_terminal when execution_id matches."""
    thread = {
        "status": ThreadStatus.ACTIVE,
        "dispatch_links": [
            {
                "execution_id": "exec-fail",
                "pipeline_id": "cdp-generate",
                "terminal_status": "failed",
            }
        ],
    }
    comp = {"mode": "proof_reply_from", "from_agent": "web-anthropic"}
    turns = [
        _turn(1, "cursor"),
        _turn(
            2,
            "web-anthropic",
            subject="cdp FAILED — deadbeef",
            body=SPECIMEN_347_BODY,
        ),
    ]
    assert not is_complete(thread, turns, after_turn=1, completion=comp)
    assert (
        derive_status(
            thread,
            turns,
            after_turn=1,
            completion=comp,
            execution_id="exec-fail",
        )
        == "producer_terminal"
    )


def test_non_cdp_generate_failed_link_stays_predicate_unmet():
    """SDK failed link must not satisfy producer_terminal (M4 guard)."""
    thread = {
        "status": ThreadStatus.ACTIVE,
        "dispatch_links": [
            {
                "execution_id": "exec-sdk",
                "pipeline_id": "cursor-sdk-generate",
                "terminal_status": "failed",
            }
        ],
    }
    comp = {"mode": "proof_reply_from", "from_agent": "web-anthropic"}
    turns = [
        _turn(1, "cursor"),
        _turn(
            2,
            "web-anthropic",
            subject="cdp FAILED — deadbeef",
            body=SPECIMEN_347_BODY,
        ),
    ]
    assert (
        derive_status(
            thread,
            turns,
            after_turn=1,
            completion=comp,
            execution_id="exec-sdk",
        )
        == "predicate_unmet"
    )


def test_sdk_completed_without_proof_is_producer_terminal():
    """a:38447 — pinned completed link with no proof on waited thread fail-closes."""
    thread = {
        "status": ThreadStatus.ACTIVE,
        "dispatch_links": [
            {
                "execution_id": "883d2ea2",
                "pipeline_id": "cursor-sdk-generate",
                "terminal_status": "completed",
            }
        ],
    }
    comp = {"mode": "proof_reply_from", "from_agent": "cursor-sdk"}
    # Specimen 15469: admit-only after worker CLOSEOUT completed elsewhere.
    turns = [_turn(1, "dispatch", subject="cursor-sdk generate admitted")]
    assert not is_complete(thread, turns, after_turn=0, completion=comp)
    assert (
        derive_status(
            thread,
            turns,
            after_turn=0,
            completion=comp,
            execution_id="883d2ea2",
        )
        == "producer_terminal"
    )
    assert (
        derive_status(
            thread,
            turns,
            after_turn=1,
            completion=comp,
            execution_id="883d2ea2",
        )
        == "producer_terminal"
    )


def test_classify_producer_link_unknown_without_execution_id() -> None:
    assert classify_producer_link(execution_id=None, dispatch_links=[]) == {
        "execution_id": None,
        "pipeline_id": None,
        "state": "unknown",
        "terminal_status": None,
        "linked_at": None,
        "delivery_at": None,
        "source": "thread_dispatch_links",
        "liveness_reason": "execution_omitted",
    }


def test_classify_producer_link_unlinked_when_row_missing() -> None:
    assert classify_producer_link(
        execution_id="exec-missing",
        dispatch_links=[
            {
                "execution_id": "exec-other",
                "pipeline_id": "cdp-generate",
                "linked_at": "2026-09-07T05:41:20Z",
                "terminal_status": None,
                "delivery_at": None,
            }
        ],
    ) == {
        "execution_id": "exec-missing",
        "pipeline_id": None,
        "state": "unlinked",
        "terminal_status": None,
        "linked_at": None,
        "delivery_at": None,
        "source": "thread_dispatch_links",
        "liveness_reason": "no_row",
    }


def test_classify_producer_link_in_flight_from_gate0_payload() -> None:
    """Gate-0 captured row stays in_flight only inside the admit grace."""
    row = {
        "execution_id": "d6a93d64-18a9-4779-8238-89d6af49e415",
        "pipeline_id": "cdp-generate",
        "linked_at": "2026-09-07T05:41:20Z",
        "terminal_status": None,
        "delivery_at": None,
    }
    assert classify_producer_link(
        execution_id="d6a93d64-18a9-4779-8238-89d6af49e415",
        dispatch_links=[row],
        now=datetime(2026, 9, 7, 5, 42, 0, tzinfo=UTC),
    ) == {
        "execution_id": "d6a93d64-18a9-4779-8238-89d6af49e415",
        "pipeline_id": "cdp-generate",
        "state": "in_flight",
        "terminal_status": None,
        "linked_at": "2026-09-07T05:41:20Z",
        "delivery_at": None,
        "source": "thread_dispatch_links",
        "liveness_reason": "admit_grace",
    }


def test_dead_stream_without_terminal_write_is_not_in_flight() -> None:
    """a:36832 specimen: stream died, link never terminalized.

    Seven days after admit the row is still terminal_status NULL and
    delivery_at NULL. The reader reports unknown, not in_flight, and does
    not write terminal_status. A live witness still reads in_flight. A dead
    witness reports stream_dead_no_terminal without a terminal write.
    a:36651 (live producer wrongly terminalized) stays the writer-side guard
    in test_terminal_execution_scope.py.
    """
    row = {
        "execution_id": "96f5f3f0-2867-477a-99e5-d79573d77d1e",
        "pipeline_id": "cdp-generate",
        "linked_at": "2026-09-22T02:44:02Z",
        "terminal_status": None,
        "delivery_at": None,
    }
    observed = datetime(2026, 9, 29, 6, 5, 58, tzinfo=UTC)
    stale = classify_producer_link(
        execution_id=row["execution_id"],
        dispatch_links=[row],
        now=observed,
    )
    assert stale["state"] == "unknown"
    assert stale["liveness_reason"] == "no_liveness_signal"
    assert stale["terminal_status"] is None
    assert row["terminal_status"] is None

    dead = classify_producer_link(
        execution_id=row["execution_id"],
        dispatch_links=[row],
        now=observed,
        liveness_witness="dead",
    )
    assert dead["state"] == "unknown"
    assert dead["liveness_reason"] == "stream_dead_no_terminal"
    assert row["terminal_status"] is None

    live = classify_producer_link(
        execution_id=row["execution_id"],
        dispatch_links=[row],
        now=observed,
        liveness_witness="live",
    )
    assert live["state"] == "in_flight"
    assert live["liveness_reason"] == "witness_live"
    assert row["terminal_status"] is None


def _past_grace_row() -> dict:
    return {
        "execution_id": "67aae3ee-ff0b-4e63-bfad-de87ceac2f93",
        "pipeline_id": "cursor-sdk-generate",
        "linked_at": "2026-09-29T06:38:48Z",
        "terminal_status": None,
        "delivery_at": None,
    }


def test_reader_witness_skip_live_is_in_flight_without_terminal_write(
    monkeypatch,
) -> None:
    """Past grace, SKIP_LIVE reads in_flight / witness_live and does not terminalize."""
    from agent_bus_store.sdk_liveness import LivenessVerdict, reader_liveness_witness

    monkeypatch.setattr(
        "agent_bus_store.sdk_liveness.evaluate_link_liveness",
        lambda **_kwargs: (LivenessVerdict.SKIP_LIVE, "worker_live", None),
    )
    row = _past_grace_row()
    observed = datetime(2026, 9, 29, 6, 44, tzinfo=UTC)
    witness = reader_liveness_witness(
        thread_id="12286",
        execution_id=row["execution_id"],
        linked_at=row["linked_at"],
        now=observed,
    )
    assert witness == "live"
    classified = classify_producer_link(
        execution_id=row["execution_id"],
        dispatch_links=[row],
        now=observed,
        liveness_witness=witness,
    )
    assert classified["state"] == "in_flight"
    assert classified["liveness_reason"] == "witness_live"
    assert classified["terminal_status"] is None
    assert row["terminal_status"] is None


def test_reader_witness_heartbeat_stale_is_unknown_without_terminal_write(
    monkeypatch,
) -> None:
    """Past grace, heartbeat_stale reads unknown / stream_dead_no_terminal."""
    from agent_bus_store.sdk_liveness import LivenessVerdict, reader_liveness_witness

    monkeypatch.setattr(
        "agent_bus_store.sdk_liveness.evaluate_link_liveness",
        lambda **_kwargs: (LivenessVerdict.ALLOW_ORPHAN, "heartbeat_stale", None),
    )
    row = _past_grace_row()
    observed = datetime(2026, 9, 29, 6, 44, tzinfo=UTC)
    witness = reader_liveness_witness(
        thread_id="12286",
        execution_id=row["execution_id"],
        linked_at=row["linked_at"],
        now=observed,
    )
    assert witness == "dead"
    classified = classify_producer_link(
        execution_id=row["execution_id"],
        dispatch_links=[row],
        now=observed,
        liveness_witness=witness,
    )
    assert classified["state"] == "unknown"
    assert classified["liveness_reason"] == "stream_dead_no_terminal"
    assert classified["terminal_status"] is None
    assert row["terminal_status"] is None


def test_reader_witness_defer_stays_no_liveness_signal(monkeypatch) -> None:
    """Past grace, DEFER (probe error or timeout) stays unknown / no_liveness_signal."""
    from agent_bus_store.sdk_liveness import LivenessVerdict, reader_liveness_witness

    monkeypatch.setattr(
        "agent_bus_store.sdk_liveness.evaluate_link_liveness",
        lambda **_kwargs: (LivenessVerdict.DEFER, "probe_unreachable:timeout", None),
    )
    row = _past_grace_row()
    observed = datetime(2026, 9, 29, 6, 44, tzinfo=UTC)
    witness = reader_liveness_witness(
        thread_id="12286",
        execution_id=row["execution_id"],
        linked_at=row["linked_at"],
        now=observed,
    )
    assert witness is None
    classified = classify_producer_link(
        execution_id=row["execution_id"],
        dispatch_links=[row],
        now=observed,
        liveness_witness=witness,
    )
    assert classified["state"] == "unknown"
    assert classified["liveness_reason"] == "no_liveness_signal"
    assert row["terminal_status"] is None


def test_reader_witness_other_verdicts_do_not_map_to_live_or_dead(
    monkeypatch,
) -> None:
    """404, mismatch, and terminal backfill stay None. They are not death or life."""
    from agent_bus_store.sdk_liveness import LivenessVerdict, reader_liveness_witness

    observed = datetime(2026, 9, 29, 6, 44, tzinfo=UTC)
    cases = (
        (LivenessVerdict.ALLOW_ORPHAN, "probe_not_found", None),
        (LivenessVerdict.ALLOW_ORPHAN, "execution_id_mismatch", None),
        (LivenessVerdict.TERMINAL_BACKFILL, "probe_terminal", "failed"),
    )

    def _probe_for(verdict, reason, terminal):
        def _probe(**_kwargs):
            return verdict, reason, terminal

        return _probe

    for verdict, reason, terminal in cases:
        monkeypatch.setattr(
            "agent_bus_store.sdk_liveness.evaluate_link_liveness",
            _probe_for(verdict, reason, terminal),
        )
        witness = reader_liveness_witness(
            thread_id="12286",
            execution_id="67aae3ee-ff0b-4e63-bfad-de87ceac2f93",
            linked_at="2026-09-29T06:38:48Z",
            now=observed,
        )
        assert witness is None, reason


def test_cdp_generate_reader_witness_uses_stargate_probe(monkeypatch) -> None:
    """AC2: cdp-generate links probe Stargate, not GIW dispatch-status."""
    from agent_bus_store.producer_witness import CdpLegProbeResult, WitnessVerdict
    from agent_bus_store.sdk_liveness import reader_liveness_witness

    giw_called: list[str] = []

    def _giw(**kwargs: object):
        giw_called.append("giw")
        raise AssertionError("GIW probe must not run for cdp-generate")

    monkeypatch.setattr(
        "agent_bus_store.sdk_liveness.evaluate_link_liveness",
        _giw,
    )
    monkeypatch.setattr(
        "agent_bus_store.producer_witness.probe_cdp_leg_status",
        lambda _eid: CdpLegProbeResult(
            WitnessVerdict.LIVE,
            "leg_open",
            {"found": True, "open": True},
        ),
    )
    row = {
        "execution_id": "cdp-exec-1",
        "pipeline_id": "cdp-generate",
        "linked_at": "2026-09-29T06:38:48Z",
    }
    observed = datetime(2026, 9, 29, 6, 44, tzinfo=UTC)
    witness = reader_liveness_witness(
        thread_id="16555",
        execution_id=row["execution_id"],
        linked_at=row["linked_at"],
        now=observed,
        pipeline_id=row["pipeline_id"],
    )
    assert witness == "live"
    assert giw_called == []


def test_reader_witness_inside_grace_does_not_probe(monkeypatch) -> None:
    """Inside the admit grace the probe is not called and classification stays admit_grace."""
    from agent_bus_store.sdk_liveness import reader_liveness_witness

    def _boom(**_kwargs):
        raise AssertionError("probe called inside grace")

    monkeypatch.setattr(
        "agent_bus_store.sdk_liveness.evaluate_link_liveness",
        _boom,
    )
    observed = datetime(2026, 9, 29, 6, 39, 0, tzinfo=UTC)
    linked_at = "2026-09-29T06:38:48Z"
    row = {
        "execution_id": "67aae3ee-ff0b-4e63-bfad-de87ceac2f93",
        "pipeline_id": "cursor-sdk-generate",
        "linked_at": linked_at,
        "terminal_status": None,
        "delivery_at": None,
    }
    witness = reader_liveness_witness(
        thread_id="12286",
        execution_id=row["execution_id"],
        linked_at=linked_at,
        now=observed,
    )
    assert witness is None
    classified = classify_producer_link(
        execution_id=row["execution_id"],
        dispatch_links=[row],
        now=observed,
        liveness_witness=witness,
    )
    assert classified["state"] == "in_flight"
    assert classified["liveness_reason"] == "admit_grace"
    assert row["terminal_status"] is None


def test_cursor_sdk_park_and_resume_do_not_complete_wait() -> None:
    """Park and resume notices are not the dispatch reply the watcher waits for."""
    thread = {"status": ThreadStatus.ACTIVE}
    turns = [
        _turn(1, "dispatch"),
        _turn(
            2,
            "cursor-sdk",
            subject="cursor-sdk dispatch d1 PARKED (for GIW restart i)",
            body='{"status": "parked"}',
        ),
        _turn(
            3,
            "cursor-sdk",
            subject="cursor-sdk dispatch d1-r1 RESUMED (resume_of d1, restart i)",
            body='{"status": "resumed"}',
        ),
    ]
    for mode in ("first_reply_from", "proof_reply_from"):
        comp = {"mode": mode, "from_agent": "cursor-sdk"}
        assert not is_complete(thread, turns, after_turn=1, completion=comp)
        assert derive_status(thread, turns, after_turn=1, completion=comp) == (
            "predicate_unmet"
        )
    turns.append(
        _turn(
            4,
            "cursor-sdk",
            subject="closeout: agent-bus-write-ticket Part A",
            body="Part A landed.\nstatus: complete\n",
        )
    )
    comp = {"mode": "proof_reply_from", "from_agent": "cursor-sdk"}
    assert is_complete(thread, turns, after_turn=1, completion=comp)
    reply = qualifying_proof_reply(turns, after_turn=1, from_agent="cursor-sdk")
    assert reply is not None and reply["turn_number"] == 4


def test_classify_producer_link_terminal() -> None:
    assert (
        classify_producer_link(
            execution_id="exec-done",
            dispatch_links=[
                {
                    "execution_id": "exec-done",
                    "pipeline_id": "cdp-generate",
                    "linked_at": "2026-09-07T05:41:20Z",
                    "terminal_status": "failed",
                    "delivery_at": "2026-09-07T06:00:00Z",
                }
            ],
        )["state"]
        == "terminal"
    )


def _producer(state: str) -> dict:
    return {"state": state, "execution_id": "0e59a64f"}


def test_a39199_replay_16643_admit_chrome_while_in_flight() -> None:
    """agent-bus:16643 — cdp generate admit must not complete pinned wait (a:39199)."""
    thread = {"status": ThreadStatus.ACTIVE}
    turns = [
        _turn(6, "dispatch", subject="packet"),
        _turn(
            7,
            "cursor-sdk",
            subject="cdp generate — 062d4d460c41",
            body='{"status":"admitted"}',
        ),
    ]
    comp = {"mode": "first_reply_from", "from_agent": "cursor-sdk"}
    producer = _producer("in_flight")
    assert not wait_predicate_satisfied(
        thread,
        turns,
        after_turn=6,
        completion=comp,
        execution_id="0e59a64f",
        producer=producer,
    )
    assert (
        derive_status(
            thread,
            turns,
            after_turn=6,
            completion=comp,
            execution_id="0e59a64f",
            producer=producer,
        )
        == "predicate_unmet"
    )
    assert (
        qualifying_reply_for_wait(
            turns,
            after_turn=6,
            completion=comp,
            execution_id="0e59a64f",
            producer=producer,
        )
        is None
    )


def test_a39199_pinned_completes_on_terminal_closeout_not_admit() -> None:
    thread = {"status": ThreadStatus.ACTIVE}
    turns = [
        _turn(6, "dispatch", subject="packet"),
        _turn(
            7,
            "cursor-sdk",
            subject="cdp generate — 062d4d460c41",
            body='{"status":"admitted"}',
        ),
        _turn(
            9,
            "cursor-sdk",
            subject="cursor-sdk CLOSEOUT 0e59a64f-dispatch contract=freeform",
            body="status: complete\nlanded.",
        ),
    ]
    comp = {"mode": "first_reply_from", "from_agent": "cursor-sdk"}
    producer = _producer("terminal")
    assert wait_predicate_satisfied(
        thread,
        turns,
        after_turn=6,
        completion=comp,
        execution_id="0e59a64f",
        producer=producer,
    )
    reply = qualifying_reply_for_wait(
        turns,
        after_turn=6,
        completion=comp,
        execution_id="0e59a64f",
        producer=producer,
    )
    assert reply is not None and reply["turn_number"] == 9


def test_a39199_replay_16643_admit_chrome_while_producer_unknown() -> None:
    """Past grace / probe-null: admit chrome must not complete pinned wait (S1)."""
    thread = {"status": ThreadStatus.ACTIVE}
    turns = [
        _turn(6, "dispatch", subject="packet"),
        _turn(
            7,
            "cursor-sdk",
            subject="cdp generate — 062d4d460c41",
            body='{"status":"admitted"}',
        ),
    ]
    comp = {"mode": "first_reply_from", "from_agent": "cursor-sdk"}
    producer = _producer("unknown")
    assert not wait_predicate_satisfied(
        thread,
        turns,
        after_turn=6,
        completion=comp,
        execution_id="0e59a64f",
        producer=producer,
    )
    assert (
        derive_status(
            thread,
            turns,
            after_turn=6,
            completion=comp,
            execution_id="0e59a64f",
            producer=producer,
        )
        == "predicate_unmet"
    )
    assert (
        qualifying_reply_for_wait(
            turns,
            after_turn=6,
            completion=comp,
            execution_id="0e59a64f",
            producer=producer,
        )
        is None
    )


def test_a39199_unknown_producer_substantive_reply_stays_blocked() -> None:
    """Non-terminal link: unknown producer blocks reply even when closeout exists."""
    thread = {"status": ThreadStatus.ACTIVE}
    turns = [
        _turn(1, "dispatch"),
        _turn(
            2,
            "cursor-sdk",
            subject="cursor-sdk CLOSEOUT 0e59a64f-dispatch contract=freeform",
            body="status: complete\nlanded.",
        ),
    ]
    comp = {"mode": "first_reply_from", "from_agent": "cursor-sdk"}
    producer = _producer("unknown")
    assert not wait_predicate_satisfied(
        thread,
        turns,
        after_turn=1,
        completion=comp,
        execution_id="0e59a64f",
        producer=producer,
    )


_EXEC_9758 = "0c13ed79-781f-47db-8835-7946b0575b79"


def test_pinned_proof_blocked_while_in_flight_then_complete_when_terminal() -> None:
    """Pinned proof_reply_from stays blocked while producer runs (inc 3 / ¬a:39323)."""
    thread = {"status": ThreadStatus.ACTIVE}
    turns = [
        _turn(340, "dispatch", subject="packet"),
        _turn(
            341,
            "web-anthropic",
            subject="cdp reply — 0c13ed79",
            body=SPECIMEN_347_BODY,
        ),
    ]
    comp = {"mode": "proof_reply_from", "from_agent": "web-anthropic"}
    in_flight = {
        "state": "in_flight",
        "execution_id": _EXEC_9758,
        "liveness_reason": "admit_grace",
        "delivery_at": None,
    }
    assert not wait_predicate_satisfied(
        thread,
        turns,
        after_turn=340,
        completion=comp,
        execution_id=_EXEC_9758,
        producer=in_flight,
    )
    assert (
        qualifying_reply_for_wait(
            turns,
            after_turn=340,
            completion=comp,
            execution_id=_EXEC_9758,
            producer=in_flight,
        )
        is None
    )
    terminal = {"state": "terminal", "execution_id": _EXEC_9758}
    assert wait_predicate_satisfied(
        thread,
        turns,
        after_turn=340,
        completion=comp,
        execution_id=_EXEC_9758,
        producer=terminal,
    )
    reply = qualifying_reply_for_wait(
        turns,
        after_turn=340,
        completion=comp,
        execution_id=_EXEC_9758,
        producer=terminal,
    )
    assert reply is not None and reply["turn_number"] == 341
    assert (
        derive_status(
            thread,
            turns,
            after_turn=340,
            completion=comp,
            execution_id=_EXEC_9758,
            producer=terminal,
        )
        == "complete"
    )


def test_a39323_pinned_proof_chrome_only_stays_unmet_while_in_flight() -> None:
    """10479 shape — chrome-only envelope must not satisfy pinned proof_reply_from."""
    thread = {"status": ThreadStatus.ACTIVE}
    turns = [
        _turn(1, "cursor"),
        _turn(
            2,
            "web-anthropic",
            subject="cdp reply — 0c13ed79",
            body=SPECIMEN_346_BODY,
        ),
    ]
    comp = {"mode": "proof_reply_from", "from_agent": "web-anthropic"}
    producer = {"state": "in_flight", "execution_id": _EXEC_9758}
    assert not wait_predicate_satisfied(
        thread,
        turns,
        after_turn=1,
        completion=comp,
        execution_id=_EXEC_9758,
        producer=producer,
    )
    assert (
        qualifying_reply_for_wait(
            turns,
            after_turn=1,
            completion=comp,
            execution_id=_EXEC_9758,
            producer=producer,
        )
        is None
    )
    assert (
        derive_status(
            thread,
            turns,
            after_turn=1,
            completion=comp,
            execution_id=_EXEC_9758,
            producer=producer,
        )
        == "predicate_unmet"
    )


def test_a39323_pinned_proof_other_execution_stays_unmet_while_in_flight() -> None:
    """A substantive reply for a different execution does not release this pin."""
    thread = {"status": ThreadStatus.ACTIVE}
    turns = [
        _turn(1, "dispatch"),
        _turn(
            2,
            "web-anthropic",
            subject="cdp reply — aaaaaaaa",
            body=SPECIMEN_347_BODY,
        ),
    ]
    comp = {"mode": "proof_reply_from", "from_agent": "web-anthropic"}
    producer = {"state": "in_flight", "execution_id": _EXEC_9758}
    assert not wait_predicate_satisfied(
        thread,
        turns,
        after_turn=1,
        completion=comp,
        execution_id=_EXEC_9758,
        producer=producer,
    )


def test_unpinned_wait_unchanged_with_cdp_admit_turn() -> None:
    thread = {"status": ThreadStatus.ACTIVE}
    turns = [
        _turn(1, "dispatch"),
        _turn(2, "cursor-sdk", subject="cdp generate — x", body="admit"),
    ]
    comp = {"mode": "first_reply_from", "from_agent": "cursor-sdk"}
    assert is_complete(thread, turns, after_turn=1, completion=comp)
    assert derive_status(thread, turns, after_turn=1, completion=comp) == "complete"


def _cursor_sdk_generate_link(*, linked_at: str, terminal_status=None) -> dict:
    return {
        "execution_id": "d6a93d64-18a9-4779-8238-89d6af49e415",
        "pipeline_id": "cursor-sdk-generate",
        "linked_at": linked_at,
        "terminal_status": terminal_status,
        "delivery_at": None,
    }


def _inc3_admit_only_turns() -> list:
    return [
        _turn(1, "dispatch", subject="team_dispatch packet"),
        _turn(
            2,
            "dispatch",
            subject="cursor-sdk generate admitted",
            body="Worker thread `26912` — poll via poll_hint.",
        ),
    ]


def test_inc3_unpinned_first_reply_blocked_at_60s_and_600s_link_age() -> None:
    """Done-when: admit-only thread must not complete while producer is live."""
    thread = {"status": ThreadStatus.ACTIVE}
    turns = _inc3_admit_only_turns()
    comp = {"mode": "first_reply_from", "from_agent": "cursor-sdk"}
    scenarios = (
        (
            _cursor_sdk_generate_link(linked_at="2026-12-08T16:00:00Z"),
            datetime(2026, 12, 8, 16, 1, 0, tzinfo=UTC),
        ),
        (
            _cursor_sdk_generate_link(linked_at="2026-12-08T15:00:00Z"),
            datetime(2026, 12, 8, 16, 10, 0, tzinfo=UTC),
        ),
    )
    for link, now in scenarios:
        producers = project_thread_producers([link], now=now)
        assert not wait_predicate_satisfied(
            thread,
            turns,
            after_turn=1,
            completion=comp,
            dispatch_links=[link],
            producers=producers,
        )


def test_inc3_unpinned_proof_reply_blocked_at_60s_and_600s_link_age() -> None:
    thread = {"status": ThreadStatus.ACTIVE}
    turns = _inc3_admit_only_turns()
    comp = {"mode": "proof_reply_from", "from_agent": "dispatch"}
    scenarios = (
        (
            _cursor_sdk_generate_link(linked_at="2026-12-08T16:00:00Z"),
            datetime(2026, 12, 8, 16, 1, 0, tzinfo=UTC),
        ),
        (
            _cursor_sdk_generate_link(linked_at="2026-12-08T15:00:00Z"),
            datetime(2026, 12, 8, 16, 10, 0, tzinfo=UTC),
        ),
    )
    for link, now in scenarios:
        producers = project_thread_producers([link], now=now)
        assert not wait_predicate_satisfied(
            thread,
            turns,
            after_turn=1,
            completion=comp,
            dispatch_links=[link],
            producers=producers,
        )


def test_inc3_unpinned_completes_when_link_terminal_and_closeout_exists() -> None:
    link = _cursor_sdk_generate_link(
        linked_at="2026-12-08T15:00:00Z",
        terminal_status="completed",
    )
    now = datetime(2026, 12, 8, 16, 10, 0, tzinfo=UTC)
    producers = project_thread_producers([link], now=now)
    thread = {"status": ThreadStatus.ACTIVE}
    turns = [
        *_inc3_admit_only_turns(),
        _turn(
            3,
            "cursor-sdk",
            subject="cursor-sdk CLOSEOUT d6a93d64-dispatch contract=freeform",
            body="status: complete\nlanded.",
        ),
    ]
    comp = {"mode": "first_reply_from", "from_agent": "cursor-sdk"}
    assert wait_predicate_satisfied(
        thread,
        turns,
        after_turn=1,
        completion=comp,
        dispatch_links=[link],
        producers=producers,
    )


def test_inc3_status_done_completes_while_producer_in_flight() -> None:
    """Ruling 13.2: status turns may complete while producer is still running."""
    link = _cursor_sdk_generate_link(linked_at="2026-12-08T16:00:00Z")
    now = datetime(2026, 12, 8, 16, 1, 0, tzinfo=UTC)
    producers = project_thread_producers([link], now=now)
    thread = {"status": ThreadStatus.ACTIVE}
    turns = [
        _turn(1, "dispatch", subject="packet"),
        _turn(2, "cursor-sdk", subject="status:done", body="arc complete"),
    ]
    comp = {"mode": "status:done"}
    assert wait_predicate_satisfied(
        thread,
        turns,
        after_turn=1,
        completion=comp,
        dispatch_links=[link],
        producers=producers,
    )


def test_inc3_thread_closed_completes_while_producer_in_flight() -> None:
    link = _cursor_sdk_generate_link(linked_at="2026-12-08T16:00:00Z")
    now = datetime(2026, 12, 8, 16, 1, 0, tzinfo=UTC)
    producers = project_thread_producers([link], now=now)
    thread = {"status": ThreadStatus.CLOSED}
    turns = [_turn(1, "dispatch", subject="packet")]
    comp = {"mode": "thread_closed"}
    assert wait_predicate_satisfied(
        thread,
        turns,
        after_turn=1,
        completion=comp,
        dispatch_links=[link],
        producers=producers,
    )


_OLD_STALE_EXEC = "aaaaaaaa-1111-1111-1111-111111111111"
_NEW_REUSE_EXEC = "bbbbbbbb-2222-2222-2222-222222222222"


def _stale_old_link() -> dict:
    return {
        "execution_id": _OLD_STALE_EXEC,
        "pipeline_id": "cursor-sdk-generate",
        "linked_at": "2026-12-01T10:00:00Z",
        "terminal_status": None,
        "delivery_at": None,
    }


def _stale_new_link(*, terminal_status: str | None = "completed") -> dict:
    return {
        "execution_id": _NEW_REUSE_EXEC,
        "pipeline_id": "cursor-sdk-generate",
        "linked_at": "2026-12-08T16:00:00Z",
        "terminal_status": terminal_status,
        "delivery_at": "2026-12-08T16:05:00Z" if terminal_status else None,
    }


def _reused_thread_turns() -> list:
    return [
        _turn(1, "dispatch", subject="first dispatch packet"),
        _turn(
            2,
            "dispatch",
            subject=f"cursor-sdk generate admitted {_OLD_STALE_EXEC}",
            body="older dispatch admit",
        ),
        _turn(3, "cursor-sdk", subject="cursor-sdk CLOSEOUT old", body="done"),
        _turn(4, "dispatch", subject="second dispatch packet"),
        _turn(
            5,
            "dispatch",
            subject=f"cursor-sdk generate admitted {_NEW_REUSE_EXEC}",
            body="new dispatch admit",
        ),
        _turn(
            7,
            "cursor-sdk",
            subject=f"cursor-sdk CLOSEOUT {_NEW_REUSE_EXEC[:8]}-dispatch",
            body="status: complete\nlanded.",
        ),
    ]


def test_inc3_stale_link_does_not_block_unpinned_reply_waits() -> None:
    """Past-grace stale link before after_turn must not block a later unpinned wait."""
    old_link = _stale_old_link()
    new_link = _stale_new_link()
    now = datetime(2026, 12, 8, 16, 10, 0, tzinfo=UTC)
    dispatch_links = [old_link, new_link]
    producers = project_thread_producers(
        dispatch_links,
        now=now,
        liveness_witnesses={_OLD_STALE_EXEC: "dead"},
    )
    thread = {"status": ThreadStatus.ACTIVE}
    turns = _reused_thread_turns()
    for mode, from_agent in (
        ("first_reply_from", "cursor-sdk"),
        ("proof_reply_from", "cursor-sdk"),
    ):
        comp = {"mode": mode, "from_agent": from_agent}
        assert wait_predicate_satisfied(
            thread,
            turns,
            after_turn=4,
            completion=comp,
            dispatch_links=dispatch_links,
            producers=producers,
        )


def test_inc3_reused_thread_blocks_while_new_link_in_flight() -> None:
    old_link = _stale_old_link()
    new_link = _stale_new_link(terminal_status=None)
    now = datetime(2026, 12, 8, 16, 10, 0, tzinfo=UTC)
    dispatch_links = [old_link, new_link]
    producers = project_thread_producers(dispatch_links, now=now)
    thread = {"status": ThreadStatus.ACTIVE}
    turns = _reused_thread_turns()[:6]
    comp = {"mode": "first_reply_from", "from_agent": "cursor-sdk"}
    assert not wait_predicate_satisfied(
        thread,
        turns,
        after_turn=4,
        completion=comp,
        dispatch_links=dispatch_links,
        producers=producers,
    )


def test_inc3_unpinned_rewait_after_dispatch_turn_blocks_on_progress_reply() -> None:
    """Thread 26927 — re-wait after dispatch turn while producer still runs (bus turn 2)."""
    exec_id = "554333d0-781f-47db-8835-7946b0575b79"
    exec_prefix = exec_id[:8]
    link = {
        "execution_id": exec_id,
        "pipeline_id": "cursor-sdk-generate",
        "linked_at": "2026-12-08T17:46:00Z",
        "terminal_status": None,
        "delivery_at": None,
    }
    inside_grace = datetime(2026, 12, 8, 17, 47, 0, tzinfo=UTC)
    past_grace = datetime(2026, 12, 8, 18, 0, 0, tzinfo=UTC)
    thread = {"status": ThreadStatus.ACTIVE}
    turns = [
        _turn(9, "orci-job-handle-state-wake", subject="packet pointer"),
        _turn(
            10,
            "cursor-sdk",
            subject=f"cursor-sdk generate — {exec_prefix}",
            body="admit_pending answered; worker running.",
        ),
        _turn(
            11,
            "cursor-sdk",
            subject="cursor-sdk progress",
            body=SPECIMEN_12887_PROGRESS_BODY,
        ),
        _turn(
            12,
            "cursor-sdk",
            subject="cursor-sdk progress",
            body=SPECIMEN_347_BODY,
        ),
    ]
    after_turn = 11
    dispatch_links = [link]
    for now, witnesses in (
        (inside_grace, None),
        (past_grace, {exec_id: "live"}),
    ):
        producers = project_thread_producers(
            [link],
            now=now,
            liveness_witnesses=witnesses,
        )
        for mode in ("first_reply_from", "proof_reply_from"):
            comp = {"mode": mode, "from_agent": "cursor-sdk"}
            assert not wait_predicate_satisfied(
                thread,
                turns,
                after_turn=after_turn,
                completion=comp,
                dispatch_links=dispatch_links,
                producers=producers,
            )
            assert (
                derive_status(
                    thread,
                    turns,
                    after_turn=after_turn,
                    completion=comp,
                    dispatch_links=dispatch_links,
                    producers=producers,
                )
                != "complete"
            )


def test_inc3_earlier_running_link_dead_witness_does_not_block() -> None:
    """Abandoned earlier link: reader witness dead releases a later unpinned wait."""
    old_link = _stale_old_link()
    new_link = _stale_new_link()
    now = datetime(2026, 12, 8, 16, 10, 0, tzinfo=UTC)
    dispatch_links = [old_link, new_link]
    producers = project_thread_producers(
        dispatch_links,
        now=now,
        liveness_witnesses={_OLD_STALE_EXEC: "dead"},
    )
    old_row = next(p for p in producers if p["execution_id"] == _OLD_STALE_EXEC)
    assert old_row["liveness_reason"] == "stream_dead_no_terminal"
    thread = {"status": ThreadStatus.ACTIVE}
    turns = _reused_thread_turns()
    comp = {"mode": "first_reply_from", "from_agent": "cursor-sdk"}
    assert wait_predicate_satisfied(
        thread,
        turns,
        after_turn=4,
        completion=comp,
        dispatch_links=dispatch_links,
        producers=producers,
    )


def test_inc3_unpinned_wait_held_when_after_turn_equals_dispatch_admit_turn() -> None:
    """Thread 26912 — poll_hint after_turn matches the turn that names the execution."""
    exec_id = "554333d0-781f-47db-8835-7946b0575b79"
    exec_prefix = exec_id[:8]
    link = {
        "execution_id": exec_id,
        "pipeline_id": "cursor-sdk-generate",
        "linked_at": "2026-12-08T17:46:00Z",
        "terminal_status": None,
        "delivery_at": None,
    }
    now = datetime(2026, 12, 8, 17, 47, 0, tzinfo=UTC)
    producers = project_thread_producers([link], now=now)
    thread = {"status": ThreadStatus.ACTIVE}
    turns = [
        _turn(9, "orci-job-handle-state-wake", subject="packet pointer"),
        _turn(
            10,
            "cursor-sdk",
            subject=f"cursor-sdk generate — {exec_prefix}",
            body="admit_pending answered; worker running.",
        ),
        _turn(
            11,
            "cursor-sdk",
            subject="cursor-sdk progress",
            body=SPECIMEN_347_BODY,
        ),
    ]
    after_turn = 10
    dispatch_links = [link]
    for mode in ("first_reply_from", "proof_reply_from"):
        comp = {"mode": mode, "from_agent": "cursor-sdk"}
        assert not wait_predicate_satisfied(
            thread,
            turns,
            after_turn=after_turn,
            completion=comp,
            dispatch_links=dispatch_links,
            producers=producers,
        )
        assert (
            derive_status(
                thread,
                turns,
                after_turn=after_turn,
                completion=comp,
                dispatch_links=dispatch_links,
                producers=producers,
            )
            != "complete"
        )
        assert (
            qualifying_reply_for_wait(
                turns,
                after_turn=after_turn,
                completion=comp,
                dispatch_links=dispatch_links,
            )
            is not None
        )


def test_inc3_pinned_wait_on_new_exec_ignores_stale_unknown_link() -> None:
    old_link = _stale_old_link()
    new_link = _stale_new_link()
    dispatch_links = [old_link, new_link]
    thread = {"status": ThreadStatus.ACTIVE}
    turns = _reused_thread_turns()
    comp = {"mode": "first_reply_from", "from_agent": "cursor-sdk"}
    producer = classify_producer_link(
        execution_id=_NEW_REUSE_EXEC,
        dispatch_links=dispatch_links,
        now=datetime(2026, 12, 8, 16, 10, 0, tzinfo=UTC),
    )
    assert wait_predicate_satisfied(
        thread,
        turns,
        after_turn=4,
        completion=comp,
        execution_id=_NEW_REUSE_EXEC,
        producer=producer,
        dispatch_links=dispatch_links,
    )


def test_inc3_fix6_completed_backfill_witness_releases_earlier_unpinned_wait() -> None:
    """GIW completed for an earlier null-terminal link releases unpinned reply wait."""
    old_link = _stale_old_link()
    new_link = _stale_new_link()
    now = datetime(2026, 12, 8, 16, 10, 0, tzinfo=UTC)
    dispatch_links = [old_link, new_link]
    producers = project_thread_producers(
        dispatch_links,
        now=now,
        liveness_witnesses={_OLD_STALE_EXEC: "dead"},
    )
    thread = {"status": ThreadStatus.ACTIVE}
    turns = _reused_thread_turns()
    comp = {"mode": "first_reply_from", "from_agent": "cursor-sdk"}
    assert wait_predicate_satisfied(
        thread,
        turns,
        after_turn=4,
        completion=comp,
        dispatch_links=dispatch_links,
        producers=producers,
    )


def test_inc3_fix6_probe_not_found_on_earlier_link_still_holds_unpinned_wait() -> None:
    """404 probe_not_found leaves unknown/no_liveness_signal — earlier link still holds."""
    old_link = _stale_old_link()
    new_link = _stale_new_link(terminal_status=None)
    now = datetime(2026, 12, 8, 16, 10, 0, tzinfo=UTC)
    dispatch_links = [old_link, new_link]
    producers = project_thread_producers(
        dispatch_links,
        now=now,
        liveness_witnesses={_OLD_STALE_EXEC: None},
    )
    old_row = next(p for p in producers if p["execution_id"] == _OLD_STALE_EXEC)
    assert old_row["state"] == "unknown"
    assert old_row["liveness_reason"] == "no_liveness_signal"
    thread = {"status": ThreadStatus.ACTIVE}
    turns = _reused_thread_turns()[:6]
    comp = {"mode": "first_reply_from", "from_agent": "cursor-sdk"}
    assert not wait_predicate_satisfied(
        thread,
        turns,
        after_turn=4,
        completion=comp,
        dispatch_links=dispatch_links,
        producers=producers,
    )
