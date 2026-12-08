"""HTTP tests for GET /threads/{thread_id}/wait."""

from __future__ import annotations

from fastapi.testclient import TestClient

from agent_bus_store import create_app
from agent_bus_store.auth import require_token
from agent_bus_store.routes.wait import build_wait_read_hints


def _app(tmp_path):
    app = create_app(db_path=str(tmp_path / "bus.db"))
    app.dependency_overrides[require_token] = lambda: None
    return app


def test_wait_zero_returns_snapshot_no_new_turn(tmp_path) -> None:
    with TestClient(_app(tmp_path)) as client:
        created = client.post(
            "/threads/with-turn",
            json={
                "slug": "wait-snapshot-test",
                "from": "claude-cursor",
                "to": "web",
                "subject": "handoff",
                "body": "brief",
            },
        )
        assert created.status_code == 201
        thread_id = created.json()["thread"]["id"]

        resp = client.get(
            f"/threads/{thread_id}/wait"
            "?after_turn=1&wait=0&completion=first_reply_from&from_agent=claude-web"
        )
        assert resp.status_code == 200
        body = resp.json()
        assert body["status"] == "no_new_turn"
        assert body["complete"] is False
        assert body["push_required"] is False
        assert body["thread_id"] == thread_id
        assert body["producer"] == {
            "execution_id": None,
            "pipeline_id": None,
            "state": "unknown",
            "terminal_status": None,
            "linked_at": None,
            "delivery_at": None,
            "source": "thread_dispatch_links",
            "liveness_reason": "execution_omitted",
        }
        assert body["producers"] == []


def test_wait_complete_after_qualifying_reply(tmp_path) -> None:
    with TestClient(_app(tmp_path)) as client:
        created = client.post(
            "/threads/with-turn",
            json={
                "slug": "wait-complete-test",
                "from": "claude-cursor",
                "to": "web",
                "subject": "handoff",
                "body": "brief",
                "tags": ["bus_lifecycle:persistent"],
            },
        )
        assert created.status_code == 201
        thread_id = created.json()["thread"]["id"]

        reply = client.post(
            "/turns",
            json={
                "thread": thread_id,
                "from": "claude-web",
                "to": "cursor",
                "subject": "re: handoff",
                "body": "done",
                "after_turn": 1,
            },
        )
        assert reply.status_code == 201

        resp = client.get(
            f"/threads/{thread_id}/wait"
            "?after_turn=1&wait=0&completion=first_reply_from&from_agent=claude-web"
        )
        assert resp.status_code == 200
        body = resp.json()
        assert body["status"] == "complete"
        assert body["complete"] is True
        assert body["qualifying_reply_turn"] == 2
        assert body["producer"]["state"] == "unknown"
        nudge = body["suggested_next"]
        assert nudge is not None
        assert nudge["phase"] == "consult_turn_posted"
        assert nudge["consult_turn"] == 2
        assert nudge["pointer_turn"] == 1
        assert any(s["action"] == "close_handoff_thread" for s in nudge["steps"])


def test_wait_suggested_next_absent_when_thread_closed(tmp_path) -> None:
    with TestClient(_app(tmp_path)) as client:
        created = client.post(
            "/threads/with-turn",
            json={
                "slug": "wait-closed-test",
                "from": "claude-cursor",
                "to": "web",
                "subject": "handoff",
                "body": "brief",
            },
        )
        thread_id = created.json()["thread"]["id"]
        client.post(
            "/turns",
            json={
                "thread": thread_id,
                "from": "claude-web",
                "to": "cursor",
                "subject": "re",
                "body": "done",
                "after_turn": 1,
            },
        )
        close = client.patch(
            f"/threads/{thread_id}/close",
            json={"summary": "done"},
        )
        assert close.status_code == 200
        resp = client.get(
            f"/threads/{thread_id}/wait"
            "?after_turn=1&wait=0&completion=first_reply_from&from_agent=claude-web"
        )
        body = resp.json()
        assert body["complete"] is True
        assert body["suggested_next"] is None


def test_wait_alias_canonical_hint_legacy_reply(tmp_path) -> None:
    with TestClient(_app(tmp_path)) as client:
        created = client.post(
            "/threads/with-turn",
            json={
                "slug": "wait-alias-test",
                "from": "claude-cursor",
                "to": "claude-cursor",
                "subject": "handoff",
                "body": "brief",
            },
        )
        thread_id = created.json()["thread"]["id"]
        client.post(
            "/turns",
            json={
                "thread": thread_id,
                "from": "cursor",
                "to": "claude-cursor",
                "subject": "re",
                "body": "findings",
                "after_turn": 1,
            },
        )
        resp = client.get(
            f"/threads/{thread_id}/wait"
            "?after_turn=1&wait=0&completion=first_reply_from&from_agent=claude-cursor"
        )
        body = resp.json()
        assert body["complete"] is True
        assert body["qualifying_reply_turn"] == 2


def test_wait_disposition_one_correction_dead_wait_422(tmp_path) -> None:
    with TestClient(_app(tmp_path)) as client:
        created = client.post(
            "/threads/with-turn",
            json={
                "slug": "wait-dead-wait-test",
                "from": "web-anthropic",
                "to": "cursor",
                "subject": "DISPOSITION CLOSEOUT — one correction",
                "body": (
                    "TYPE: DISPOSITION\n"
                    "verdict: one correction\n\n"
                    "Amend the closeout fields.\n"
                ),
            },
        )
        assert created.status_code == 201
        thread_id = created.json()["thread"]["id"]

        resp = client.get(
            f"/threads/{thread_id}/wait"
            "?after_turn=1&wait=55&completion=first_reply_from&from_agent=cursor"
        )
        assert resp.status_code == 422
        detail = resp.json()["detail"]
        assert detail["error"] == "dead_wait_no_auto_producer"
        assert detail["pointer_turn"] == 1
        assert "agent_bus.request" in detail["message"]


def test_wait_disposition_ratify_does_not_422(tmp_path) -> None:
    with TestClient(_app(tmp_path)) as client:
        created = client.post(
            "/threads/with-turn",
            json={
                "slug": "wait-ratify-ok",
                "from": "web-anthropic",
                "to": "cursor",
                "subject": "DISPOSITION — RATIFIED",
                "body": "TYPE: DISPOSITION\nverdict: ratify\n",
            },
        )
        thread_id = created.json()["thread"]["id"]
        resp = client.get(
            f"/threads/{thread_id}/wait"
            "?after_turn=1&wait=0&completion=first_reply_from&from_agent=cursor"
        )
        assert resp.status_code == 200
        assert resp.json()["complete"] is False


def test_wait_status_done_with_admit_turn_is_predicate_unmet(tmp_path) -> None:
    """HTTP snapshot: status:done wait over an admit turn is not no_new_turn."""
    with TestClient(_app(tmp_path)) as client:
        created = client.post(
            "/threads/with-turn",
            json={
                "slug": "wait-predicate-unmet",
                "from": "web-anthropic",
                "to": "cursor-auto",
                "subject": "request",
                "body": "DIRECTIVE",
            },
        )
        assert created.status_code == 201
        thread_id = created.json()["thread"]["id"]
        admit = client.post(
            "/turns",
            json={
                "thread": thread_id,
                "from": "cursor-auto",
                "to": "web-anthropic",
                "subject": "status:admitted — nested dispatch",
                "body": "admitted",
                "after_turn": 1,
            },
        )
        assert admit.status_code == 201

        empty = client.get(
            f"/threads/{thread_id}/wait?after_turn=2&wait=0&completion=status:done"
        )
        assert empty.status_code == 200
        assert empty.json()["status"] == "no_new_turn"
        assert empty.json()["complete"] is False
        assert empty.json()["qualifying_reply_turn"] is None

        advanced = client.get(
            f"/threads/{thread_id}/wait?after_turn=1&wait=0&completion=status:done"
        )
        assert advanced.status_code == 200
        body = advanced.json()
        assert body["status"] == "predicate_unmet"
        assert body["complete"] is False
        assert body["turn_count"] == 2
        assert body["qualifying_reply_turn"] is None


def test_wait_proof_reply_from_specimen_346_predicate_unmet(tmp_path) -> None:
    from chat_harvest.test_chrome import SPECIMEN_346_BODY

    with TestClient(_app(tmp_path)) as client:
        created = client.post(
            "/threads/with-turn",
            json={
                "slug": "wait-proof-chrome-stub",
                "from": "claude-cursor",
                "to": "web-anthropic",
                "subject": "handoff",
                "body": "brief",
            },
        )
        thread_id = created.json()["thread"]["id"]
        client.post(
            "/turns",
            json={
                "thread": thread_id,
                "from": "web-anthropic",
                "to": "cursor",
                "subject": "cdp reply — a76a67d3",
                "body": SPECIMEN_346_BODY,
                "after_turn": 1,
            },
        )
        resp = client.get(
            f"/threads/{thread_id}/wait"
            "?after_turn=1&wait=0&completion=proof_reply_from&from_agent=web-anthropic"
        )
        body = resp.json()
        assert body["status"] == "predicate_unmet"
        assert body["complete"] is False
        assert body["qualifying_reply_turn"] is None


def test_wait_proof_reply_from_specimen_347_complete(tmp_path) -> None:
    from chat_harvest.test_chrome import SPECIMEN_347_BODY

    with TestClient(_app(tmp_path)) as client:
        created = client.post(
            "/threads/with-turn",
            json={
                "slug": "wait-proof-substantive",
                "from": "claude-cursor",
                "to": "web-anthropic",
                "subject": "handoff",
                "body": "brief",
            },
        )
        thread_id = created.json()["thread"]["id"]
        client.post(
            "/turns",
            json={
                "thread": thread_id,
                "from": "web-anthropic",
                "to": "cursor",
                "subject": "cdp reply — b87b78e4",
                "body": SPECIMEN_347_BODY,
                "after_turn": 1,
            },
        )
        resp = client.get(
            f"/threads/{thread_id}/wait"
            "?after_turn=1&wait=0&completion=proof_reply_from&from_agent=web-anthropic"
        )
        body = resp.json()
        assert body["status"] == "complete"
        assert body["complete"] is True
        assert body["qualifying_reply_turn"] == 2


def test_wait_pinned_execution_id_omits_sibling_producers(tmp_path) -> None:
    """Pinned wait=0 returns only the named producer (a:39827).

    The break is a thread with many dispatch links: the snapshot used to
    list every link beside the pin (~14 KB, KERNEL-H). Sibling rows must
    be absent whether the pin is linked or missing.
    """
    from agent_bus_store.db import admit_dispatch

    with TestClient(_app(tmp_path)) as client:
        created = client.post(
            "/threads/with-turn",
            json={
                "slug": "wait-pinned-siblings",
                "from": "claude-cursor",
                "to": "web-anthropic",
                "subject": "handoff",
                "body": "brief",
                "lifecycle_state": "pending",
            },
        )
        assert created.status_code == 201
        thread_id = created.json()["thread"]["id"]
        for execution_id in ("exec-pin", "exec-sib-1", "exec-sib-2"):
            admit_dispatch(
                thread_id=thread_id,
                execution_id=execution_id,
                pipeline_id="cursor-sdk-generate",
            )
        pinned = client.get(
            f"/threads/{thread_id}/wait"
            "?after_turn=1&wait=0&completion=first_reply_from"
            "&from_agent=web-anthropic&execution_id=exec-pin"
        )
        assert pinned.status_code == 200
        pinned_body = pinned.json()
        assert pinned_body["producers"] == [pinned_body["producer"]]
        assert pinned_body["producer"]["execution_id"] == "exec-pin"
        missing = client.get(
            f"/threads/{thread_id}/wait"
            "?after_turn=1&wait=0&completion=first_reply_from"
            "&from_agent=web-anthropic&execution_id=exec-missing"
        )
        assert missing.status_code == 200
        missing_body = missing.json()
        assert [row["execution_id"] for row in missing_body["producers"]] == [
            "exec-missing"
        ]
        assert missing_body["producer"]["state"] == "unlinked"
        unpinned = client.get(
            f"/threads/{thread_id}/wait"
            "?after_turn=1&wait=0&completion=first_reply_from"
            "&from_agent=web-anthropic"
        )
        assert unpinned.status_code == 200
        assert {row["execution_id"] for row in unpinned.json()["producers"]} == {
            "exec-pin",
            "exec-sib-1",
            "exec-sib-2",
        }


def test_wait_producer_unlinked_when_execution_id_has_no_row(tmp_path) -> None:
    with TestClient(_app(tmp_path)) as client:
        created = client.post(
            "/threads/with-turn",
            json={
                "slug": "wait-producer-unlinked",
                "from": "claude-cursor",
                "to": "web-anthropic",
                "subject": "handoff",
                "body": "brief",
            },
        )
        thread_id = created.json()["thread"]["id"]
        resp = client.get(
            f"/threads/{thread_id}/wait"
            "?after_turn=1&wait=0&completion=proof_reply_from"
            "&from_agent=web-anthropic&execution_id=exec-missing"
        )
        body = resp.json()
        assert body["producer"] == {
            "execution_id": "exec-missing",
            "pipeline_id": None,
            "state": "unlinked",
            "terminal_status": None,
            "linked_at": None,
            "delivery_at": None,
            "source": "thread_dispatch_links",
            "liveness_reason": "no_row",
        }


def test_wait_producer_in_flight_when_link_row_exists(tmp_path) -> None:
    from agent_bus_store.db import admit_dispatch

    with TestClient(_app(tmp_path)) as client:
        created = client.post(
            "/threads/with-turn",
            json={
                "slug": "wait-producer-in-flight",
                "from": "claude-cursor",
                "to": "web-anthropic",
                "subject": "handoff",
                "body": "brief",
                "lifecycle_state": "pending",
            },
        )
        thread_id = created.json()["thread"]["id"]
        admit_dispatch(
            thread_id=thread_id,
            execution_id="d6a93d64-18a9-4779-8238-89d6af49e415",
            pipeline_id="cdp-generate",
        )
        resp = client.get(
            f"/threads/{thread_id}/wait"
            "?after_turn=1&wait=0&completion=proof_reply_from"
            "&from_agent=web-anthropic"
            "&execution_id=d6a93d64-18a9-4779-8238-89d6af49e415"
        )
        body = resp.json()
        assert body["producer"]["state"] == "in_flight"
        assert body["producer"]["pipeline_id"] == "cdp-generate"
        assert (
            body["producer"]["execution_id"] == "d6a93d64-18a9-4779-8238-89d6af49e415"
        )
        assert body["producer"]["linked_at"] is not None
        assert body["producers"] == [body["producer"]]


def test_wait_producers_orders_in_flight_before_recent_terminal(tmp_path) -> None:
    from datetime import UTC, datetime, timedelta

    from agent_bus_store.db import admit_dispatch
    from agent_bus_store.db.connection import connect

    with TestClient(_app(tmp_path)) as client:
        created = client.post(
            "/threads/with-turn",
            json={
                "slug": "wait-producers-order",
                "from": "claude-cursor",
                "to": "web-anthropic",
                "subject": "handoff",
                "body": "brief",
                "lifecycle_state": "pending",
            },
        )
        thread_id = created.json()["thread"]["id"]
        admit_dispatch(
            thread_id=thread_id,
            execution_id="exec-old-terminal",
            pipeline_id="cdp-generate",
        )
        admit_dispatch(
            thread_id=thread_id,
            execution_id="exec-in-flight",
            pipeline_id="cursor-sdk-generate",
        )
        recent = (datetime.now(UTC) - timedelta(hours=1)).isoformat()
        stale = (datetime.now(UTC) - timedelta(days=2)).isoformat()
        with connect() as conn:
            conn.execute(
                "UPDATE thread_dispatch_links "
                "SET terminal_status = 'completed', delivery_at = ? "
                "WHERE thread_id = ? AND execution_id = ?",
                (recent, thread_id, "exec-old-terminal"),
            )
            conn.execute(
                "UPDATE thread_dispatch_links "
                "SET terminal_status = 'completed', delivery_at = ? "
                "WHERE thread_id = ? AND execution_id = ?",
                (stale, thread_id, "exec-stale-terminal"),
            )
            conn.execute(
                "INSERT INTO thread_dispatch_links "
                "(thread_id, execution_id, pipeline_id, linked_at, terminal_status, delivery_at) "
                "VALUES (?, ?, ?, ?, 'completed', ?)",
                (
                    thread_id,
                    "exec-stale-terminal",
                    "cdp-generate",
                    stale,
                    stale,
                ),
            )
            conn.commit()

        resp = client.get(
            f"/threads/{thread_id}/wait"
            "?after_turn=1&wait=0&completion=proof_reply_from"
            "&from_agent=web-anthropic"
        )
        body = resp.json()
        assert [p["execution_id"] for p in body["producers"]] == [
            "exec-in-flight",
            "exec-old-terminal",
        ]
        assert body["producer"]["state"] == "unknown"


def test_wait_probes_all_dispatch_tied_past_grace_links(tmp_path, monkeypatch) -> None:
    """Unpinned wait probes every non-terminal link past admit grace."""
    from datetime import UTC, datetime, timedelta

    from agent_bus_store.db import admit_dispatch
    from agent_bus_store.db.connection import connect
    from agent_bus_store.sdk_liveness import LivenessVerdict

    calls: list[str | None] = []

    async def _probe(**kwargs):
        calls.append(kwargs.get("link_execution_id"))
        return LivenessVerdict.SKIP_LIVE, "worker_live", None

    monkeypatch.setattr(
        "agent_bus_store.routes.wait.evaluate_link_liveness_async",
        _probe,
    )
    with TestClient(_app(tmp_path)) as client:
        created = client.post(
            "/threads/with-turn",
            json={
                "slug": "wait-unpinned-probe",
                "from": "claude-cursor",
                "to": "web-anthropic",
                "subject": "handoff",
                "body": "brief",
                "lifecycle_state": "pending",
            },
        )
        assert created.status_code == 201
        thread_id = created.json()["thread"]["id"]
        for execution_id in ("exec-a", "exec-b"):
            admit_dispatch(
                thread_id=thread_id,
                execution_id=execution_id,
                pipeline_id="cursor-sdk-generate",
            )
        old = (datetime.now(UTC) - timedelta(hours=6)).strftime("%Y-%m-%dT%H:%M:%SZ")
        with connect() as conn:
            conn.execute(
                "UPDATE thread_dispatch_links SET linked_at = ? WHERE thread_id = ?",
                (old, thread_id),
            )
            conn.commit()
        resp = client.get(
            f"/threads/{thread_id}/wait"
            "?after_turn=1&wait=0&completion=first_reply_from"
            "&from_agent=web-anthropic"
        )
        assert resp.status_code == 200
        assert set(calls) == {"exec-a", "exec-b"}


def test_wait_probes_only_pinned_past_grace_link(tmp_path, monkeypatch) -> None:
    """N past-grace links: wait probes the pinned execution_id once.

    producers[] is that one producer. Sibling links are not listed, and
    terminal_status is not written.
    """
    from datetime import UTC, datetime, timedelta

    from agent_bus_store.db import admit_dispatch
    from agent_bus_store.db.connection import connect
    from agent_bus_store.sdk_liveness import LivenessVerdict

    calls: list[str | None] = []

    async def _probe(**kwargs):
        calls.append(kwargs.get("link_execution_id"))
        return LivenessVerdict.SKIP_LIVE, "worker_live", None

    monkeypatch.setattr(
        "agent_bus_store.routes.wait.evaluate_link_liveness_async",
        _probe,
    )
    n_links = 8
    with TestClient(_app(tmp_path)) as client:
        created = client.post(
            "/threads/with-turn",
            json={
                "slug": "wait-pinned-probe",
                "from": "claude-cursor",
                "to": "web-anthropic",
                "subject": "handoff",
                "body": "brief",
                "lifecycle_state": "pending",
            },
        )
        assert created.status_code == 201
        thread_id = created.json()["thread"]["id"]
        for i in range(n_links):
            admit_dispatch(
                thread_id=thread_id,
                execution_id=f"exec-{i}",
                pipeline_id="cursor-sdk-generate",
            )
        old = (datetime.now(UTC) - timedelta(hours=6)).strftime("%Y-%m-%dT%H:%M:%SZ")
        with connect() as conn:
            conn.execute(
                "UPDATE thread_dispatch_links SET linked_at = ? WHERE thread_id = ?",
                (old, thread_id),
            )
            conn.commit()
        resp = client.get(
            f"/threads/{thread_id}/wait"
            "?after_turn=1&wait=0&completion=first_reply_from"
            "&from_agent=web-anthropic&execution_id=exec-0"
        )
        assert resp.status_code == 200
        body = resp.json()
        assert calls == ["exec-0"]
        assert body["producer"]["state"] == "in_flight"
        assert body["producer"]["liveness_reason"] == "witness_live"
        assert body["producer"]["terminal_status"] is None
        assert body["producers"] == [body["producer"]]
        assert [row["execution_id"] for row in body["producers"]] == ["exec-0"]
        with connect() as conn:
            stored = conn.execute(
                "SELECT terminal_status FROM thread_dispatch_links WHERE thread_id = ?",
                (thread_id,),
            ).fetchall()
        assert stored
        assert all(row["terminal_status"] is None for row in stored)


def test_cancel_discard_terminate_reads_producer_cancelled(tmp_path) -> None:
    """steer=cancel_discard posts terminal_status=cancelled on the link.

    The break is a live link whose terminate payload is cancelled: the writer
    rejected that status, the row stayed NULL, and wait producers[] read
    state=unknown with terminal_status=null (friction a:39453). After the
    write, the pinned producer is terminal cancelled.
    """
    from agent_bus_store.db import admit_dispatch

    with TestClient(_app(tmp_path)) as client:
        created = client.post(
            "/threads/with-turn",
            json={
                "slug": "cancel-discard-link",
                "from": "cursor",
                "to": "cursor-sdk",
                "subject": "implement",
                "body": "packet",
                "lifecycle_state": "pending",
            },
        )
        assert created.status_code == 201
        thread_id = created.json()["thread"]["id"]
        admit_dispatch(
            thread_id=thread_id,
            execution_id="exec-discard",
            pipeline_id="cursor-sdk-generate",
        )
        terminated = client.post(
            f"/threads/{thread_id}/dispatch-terminate",
            json={
                "terminal_status": "cancelled",
                "execution_id": "exec-discard",
            },
        )
        assert terminated.status_code == 200
        resp = client.get(
            f"/threads/{thread_id}/wait"
            "?after_turn=1&wait=0&completion=first_reply_from"
            "&from_agent=cursor-sdk&execution_id=exec-discard"
        )
        assert resp.status_code == 200
        body = resp.json()
        assert body["producer"]["state"] == "terminal"
        assert body["producer"]["terminal_status"] == "cancelled"
        assert body["producer"]["liveness_reason"] == "terminal_status"
        assert body["producers"] == [body["producer"]]


def _post_closeout(client: TestClient, thread_id: str) -> None:
    posted = client.post(
        "/turns",
        json={
            "thread": thread_id,
            "from": "cursor-sdk",
            "to": "cursor",
            "subject": "cursor-sdk CLOSEOUT abc contract=implement",
            "body": '{"status": "partial"}',
            "after_turn": 1,
        },
    )
    assert posted.status_code == 201


def test_wait_status_done_on_terminal_cursor_sdk_producer_is_422(tmp_path) -> None:
    """Pure cursor-sdk-generate plus a CLOSEOUT subject refuses status:done.

    The break is a terminal generate producer whose subject never starts with
    status:done: the wait must 422 before the poll, with fix_hint naming
    first_reply_from. Covers every-link generate and the tag with no links.
    """
    from agent_bus_store.db import admit_dispatch

    with TestClient(_app(tmp_path)) as client:
        created = client.post(
            "/threads/with-turn",
            json={
                "slug": "wait-status-done-generate",
                "from": "cursor",
                "to": "cursor-sdk",
                "subject": "implement",
                "body": "packet",
                "tags": ["cursor-sdk-generate"],
                "lifecycle_state": "pending",
            },
        )
        assert created.status_code == 201
        thread_id = created.json()["thread"]["id"]
        admit_dispatch(
            thread_id=thread_id,
            execution_id="exec-generate-only",
            pipeline_id="cursor-sdk-generate",
        )
        _post_closeout(client, thread_id)
        resp = client.get(
            f"/threads/{thread_id}/wait?after_turn=1&wait=0&completion=status:done"
        )
        assert resp.status_code == 422
        detail = resp.json()["detail"]
        assert detail["error"] == "cursor_sdk_status_done_unsatisfiable"
        assert "first_reply_from" in detail["fix_hint"]
        assert "complete" not in detail

        tagged = client.post(
            "/threads/with-turn",
            json={
                "slug": "wait-status-done-generate-tag",
                "from": "cursor",
                "to": "cursor-sdk",
                "subject": "implement",
                "body": "packet",
                "tags": ["cursor-sdk-generate"],
            },
        )
        assert tagged.status_code == 201
        tag_id = tagged.json()["thread"]["id"]
        _post_closeout(client, tag_id)
        tag_resp = client.get(
            f"/threads/{tag_id}/wait?after_turn=1&wait=0&completion=status:done"
        )
        assert tag_resp.status_code == 422
        assert "first_reply_from" in tag_resp.json()["detail"]["fix_hint"]


def test_wait_status_done_already_met_on_generate_thread_is_complete(
    tmp_path,
) -> None:
    """An existing status:done subject completes before the generate refuse.

    The break is refusing a pure generate thread whose later turn already
    matches the subject-prefix matcher: that wait must return complete.
    """
    from agent_bus_store.db import admit_dispatch

    with TestClient(_app(tmp_path)) as client:
        created = client.post(
            "/threads/with-turn",
            json={
                "slug": "wait-status-done-already-met",
                "from": "cursor",
                "to": "cursor-sdk",
                "subject": "implement",
                "body": "packet",
                "tags": ["cursor-sdk-generate"],
                "lifecycle_state": "pending",
            },
        )
        assert created.status_code == 201
        thread_id = created.json()["thread"]["id"]
        admit_dispatch(
            thread_id=thread_id,
            execution_id="exec-generate-met",
            pipeline_id="cursor-sdk-generate",
        )
        done = client.post(
            "/turns",
            json={
                "thread": thread_id,
                "from": "cursor-sdk",
                "to": "cursor",
                "subject": "status:done — manual",
                "body": "done",
                "after_turn": 1,
            },
        )
        assert done.status_code == 201
        resp = client.get(
            f"/threads/{thread_id}/wait?after_turn=1&wait=0&completion=status:done"
        )
        assert resp.status_code == 200
        body = resp.json()
        assert body["complete"] is True
        assert body["qualifying_reply_turn"] == 2

        past = client.get(
            f"/threads/{thread_id}/wait?after_turn=2&wait=0&completion=status:done"
        )
        assert past.status_code == 422
        assert "first_reply_from" in past.json()["detail"]["fix_hint"]


def test_wait_status_done_mixed_producer_does_not_422(tmp_path) -> None:
    """A generate link plus another producer falls through while status:done is unmet.

    The break is refusing on any cursor-sdk-generate link. The GET runs before
    a status:done subject exists, so the matcher does not return first and
    wait=0 is a normal incomplete snapshot rather than 422.
    """
    from agent_bus_store.db import admit_dispatch

    with TestClient(_app(tmp_path)) as client:
        created = client.post(
            "/threads/with-turn",
            json={
                "slug": "wait-status-done-mixed",
                "from": "cursor",
                "to": "cursor-auto",
                "subject": "implement",
                "body": "packet",
                "lifecycle_state": "pending",
            },
        )
        assert created.status_code == 201
        thread_id = created.json()["thread"]["id"]
        admit_dispatch(
            thread_id=thread_id,
            execution_id="exec-mixed-generate",
            pipeline_id="cursor-sdk-generate",
        )
        admit_dispatch(
            thread_id=thread_id,
            execution_id="exec-mixed-other",
            pipeline_id="cdp-generate",
        )
        unmet = client.get(
            f"/threads/{thread_id}/wait?after_turn=1&wait=0&completion=status:done"
        )
        assert unmet.status_code == 200
        assert unmet.json()["complete"] is False
        assert unmet.json()["status"] == "no_new_turn"
        done = client.post(
            "/turns",
            json={
                "thread": thread_id,
                "from": "cursor-auto",
                "to": "cursor",
                "subject": "status:done — other producer",
                "body": "done",
                "after_turn": 1,
            },
        )
        assert done.status_code == 201
        resp = client.get(
            f"/threads/{thread_id}/wait?after_turn=1&wait=0&completion=status:done"
        )
        assert resp.status_code == 200
        body = resp.json()
        assert body["complete"] is True
        assert body["qualifying_reply_turn"] == 2


def test_wait_status_done_without_generate_producer_completes(tmp_path) -> None:
    """Empty links without the generate tag stay on the normal wait.

    The break is vacuous all() on an empty link list. The GET runs before any
    status:done subject, so the matcher does not return first and wait=0 is
    a normal incomplete snapshot rather than 422.
    """
    with TestClient(_app(tmp_path)) as client:
        created = client.post(
            "/threads/with-turn",
            json={
                "slug": "wait-status-done-auto",
                "from": "web-anthropic",
                "to": "cursor-auto",
                "subject": "request",
                "body": "DIRECTIVE",
            },
        )
        assert created.status_code == 201
        thread_id = created.json()["thread"]["id"]
        unmet = client.get(
            f"/threads/{thread_id}/wait?after_turn=1&wait=0&completion=status:done"
        )
        assert unmet.status_code == 200
        assert unmet.json()["complete"] is False
        assert unmet.json()["status"] == "no_new_turn"
        done = client.post(
            "/turns",
            json={
                "thread": thread_id,
                "from": "cursor-auto",
                "to": "web-anthropic",
                "subject": "status:done — x",
                "body": "done",
                "after_turn": 1,
            },
        )
        assert done.status_code == 201
        resp = client.get(
            f"/threads/{thread_id}/wait?after_turn=1&wait=0&completion=status:done"
        )
        assert resp.status_code == 200
        assert resp.json()["complete"] is True


def test_build_wait_read_hints_names_newest_link() -> None:
    hints = build_wait_read_hints(
        thread_id="26912",
        dispatch_links=[
            {"execution_id": "exec-stale", "linked_at": "2026-01-01T00:00:00Z"},
            {"execution_id": "exec-newest", "linked_at": "2026-12-08T16:00:00Z"},
        ],
    )
    rearm = [line for line in hints if line.startswith("re-arm")]
    assert len(rearm) == 1
    assert "execution_id=exec-newest" in rearm[0]


_OLD_FIX6_EXEC = "aaaaaaaa-1111-1111-1111-111111111111"
_NEW_FIX6_EXEC = "bbbbbbbb-2222-2222-2222-222222222222"
_FIX6B_E1 = "cccccccc-1111-1111-1111-111111111111"
_FIX6B_E2 = "dddddddd-2222-2222-2222-222222222222"


def test_inc3_fix6b_thread_probe_completed_for_other_execution_does_not_release_e1(
    tmp_path, monkeypatch
) -> None:
    """GIW dispatch-status completed naming e2 must not release still-running e1.

    Break: two links on a reused thread share one probe payload; classify_probe
    must use sole_link=False so e1 stays in_flight while e2 reads dead.
    A sibling closeout must not complete the wait until e1 is terminal or gone.
    """
    from datetime import UTC, datetime, timedelta

    from agent_bus_store import sdk_liveness as sl
    from agent_bus_store.db import admit_dispatch
    from agent_bus_store.db.connection import connect

    async def _probe(_thread_id: str) -> sl.ProbeResult:
        return sl.ProbeResult(
            payload={"status": "completed", "execution_id": _FIX6B_E2},
            http_status=200,
            error=None,
        )

    async def _eval(**kwargs):
        kwargs["probe_fn"] = _probe
        return await sl.evaluate_link_liveness_async(**kwargs)

    monkeypatch.setattr(
        "agent_bus_store.routes.wait.evaluate_link_liveness_async",
        _eval,
    )
    with TestClient(_app(tmp_path)) as client:
        created = client.post(
            "/threads/with-turn",
            json={
                "slug": "fix6b-exec-match",
                "from": "dispatch",
                "to": "cursor-sdk",
                "subject": "packet",
                "body": "brief",
                "lifecycle_state": "pending",
            },
        )
        assert created.status_code == 201
        thread_id = created.json()["thread"]["id"]
        for execution_id in (_FIX6B_E1, _FIX6B_E2):
            admit_dispatch(
                thread_id=thread_id,
                execution_id=execution_id,
                pipeline_id="cursor-sdk-generate",
            )
        old = (datetime.now(UTC) - timedelta(days=7)).strftime("%Y-%m-%dT%H:%M:%SZ")
        with connect() as conn:
            conn.execute(
                "UPDATE thread_dispatch_links SET linked_at = ? WHERE thread_id = ?",
                (old, thread_id),
            )
            conn.commit()
        client.post(
            "/turns",
            json={
                "thread": thread_id,
                "from": "cursor-sdk",
                "to": "dispatch",
                "subject": f"cursor-sdk CLOSEOUT {_FIX6B_E2[:8]}",
                "body": "status: complete\nlanded.",
                "after_turn": 1,
            },
        )
        resp = client.get(
            f"/threads/{thread_id}/wait"
            "?after_turn=1&wait=0&completion=first_reply_from"
            "&from_agent=cursor-sdk"
        )
        assert resp.status_code == 200
        body = resp.json()
        assert body["complete"] is False
        producers = {row["execution_id"]: row for row in body["producers"]}
        assert producers[_FIX6B_E1]["state"] == "in_flight"
        assert producers[_FIX6B_E1]["liveness_reason"] == "witness_live"
        assert producers[_FIX6B_E2]["liveness_reason"] == "stream_dead_no_terminal"


def test_inc3_fix6_completed_probe_releases_unpinned_wait_on_reused_thread(
    tmp_path, monkeypatch
) -> None:
    """TERMINAL_BACKFILL completed on earlier link does not hold unpinned reply wait."""
    from datetime import UTC, datetime, timedelta

    from agent_bus_store.db import admit_dispatch
    from agent_bus_store.db.connection import connect
    from agent_bus_store.sdk_liveness import LivenessVerdict

    async def _probe(**kwargs):
        eid = kwargs.get("link_execution_id")
        if eid == _OLD_FIX6_EXEC:
            return LivenessVerdict.TERMINAL_BACKFILL, "probe_terminal", "completed"
        return LivenessVerdict.SKIP_LIVE, "worker_live", None

    monkeypatch.setattr(
        "agent_bus_store.routes.wait.evaluate_link_liveness_async",
        _probe,
    )
    with TestClient(_app(tmp_path)) as client:
        created = client.post(
            "/threads/with-turn",
            json={
                "slug": "fix6-completed-release",
                "from": "dispatch",
                "to": "cursor-sdk",
                "subject": "packet",
                "body": "brief",
                "lifecycle_state": "pending",
            },
        )
        assert created.status_code == 201
        thread_id = created.json()["thread"]["id"]
        for execution_id in (_OLD_FIX6_EXEC, _NEW_FIX6_EXEC):
            admit_dispatch(
                thread_id=thread_id,
                execution_id=execution_id,
                pipeline_id="cursor-sdk-generate",
            )
        now_s = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        old = (datetime.now(UTC) - timedelta(days=7)).strftime("%Y-%m-%dT%H:%M:%SZ")
        with connect() as conn:
            conn.execute(
                "UPDATE thread_dispatch_links SET linked_at = ? WHERE execution_id = ?",
                (old, _OLD_FIX6_EXEC),
            )
            conn.execute(
                "UPDATE thread_dispatch_links SET terminal_status = 'completed', "
                "delivery_at = ? WHERE execution_id = ?",
                (now_s, _NEW_FIX6_EXEC),
            )
            conn.commit()
        client.post(
            "/turns",
            json={
                "thread": thread_id,
                "from": "cursor-sdk",
                "to": "dispatch",
                "subject": f"cursor-sdk CLOSEOUT {_NEW_FIX6_EXEC[:8]}",
                "body": "status: complete\nlanded.",
                "after_turn": 1,
            },
        )
        resp = client.get(
            f"/threads/{thread_id}/wait"
            "?after_turn=1&wait=0&completion=first_reply_from"
            "&from_agent=cursor-sdk"
        )
        assert resp.status_code == 200
        assert resp.json()["complete"] is True


def test_inc3_fix6_status_and_thread_closed_waits_skip_liveness_probes(
    tmp_path, monkeypatch
) -> None:
    """Status-turn and thread-close modes must not call evaluate_link_liveness_async."""
    from datetime import UTC, datetime, timedelta

    from agent_bus_store.db import admit_dispatch, close_thread
    from agent_bus_store.db.connection import connect
    from agent_bus_store.sdk_liveness import LivenessVerdict

    calls: list[str | None] = []

    async def _probe(**kwargs):
        calls.append(kwargs.get("link_execution_id"))
        return LivenessVerdict.SKIP_LIVE, "worker_live", None

    monkeypatch.setattr(
        "agent_bus_store.routes.wait.evaluate_link_liveness_async",
        _probe,
    )
    with TestClient(_app(tmp_path)) as client:
        created = client.post(
            "/threads/with-turn",
            json={
                "slug": "fix6-skip-probe",
                "from": "dispatch",
                "to": "cursor-sdk",
                "subject": "packet",
                "body": "brief",
                "lifecycle_state": "pending",
            },
        )
        assert created.status_code == 201
        thread_id = created.json()["thread"]["id"]
        admit_dispatch(
            thread_id=thread_id,
            execution_id="exec-status-skip",
            pipeline_id="team-dispatch",
        )
        old = (datetime.now(UTC) - timedelta(hours=6)).strftime("%Y-%m-%dT%H:%M:%SZ")
        with connect() as conn:
            conn.execute(
                "UPDATE thread_dispatch_links SET linked_at = ? WHERE thread_id = ?",
                (old, thread_id),
            )
            conn.commit()
        client.post(
            "/turns",
            json={
                "thread": thread_id,
                "from": "cursor-sdk",
                "to": "dispatch",
                "subject": "status:done",
                "body": "arc complete",
                "after_turn": 1,
            },
        )
        calls.clear()
        status_resp = client.get(
            f"/threads/{thread_id}/wait?after_turn=1&wait=0&completion=status:done"
        )
        assert status_resp.status_code == 200
        assert status_resp.json()["complete"] is True
        assert calls == []

        close_thread(thread_id)
        closed_resp = client.get(
            f"/threads/{thread_id}/wait?after_turn=1&wait=0&completion=thread_closed"
        )
        assert closed_resp.status_code == 200
        assert closed_resp.json()["complete"] is True
        assert calls == []


_FIX6C_E1 = "eeeeeeee-1111-1111-1111-111111111111"
_FIX6C_E2 = "ffffffff-2222-2222-2222-222222222222"


def test_inc3_fix6c_completed_without_execution_id_holds_multi_link_unpinned(
    tmp_path, monkeypatch
) -> None:
    """GIW completed with no execution_id must not release either past-grace link (defect A)."""
    from datetime import UTC, datetime, timedelta

    from agent_bus_store import sdk_liveness as sl
    from agent_bus_store.db import admit_dispatch
    from agent_bus_store.db.connection import connect

    async def _probe(_thread_id: str) -> sl.ProbeResult:
        return sl.ProbeResult(
            payload={"status": "completed"},
            http_status=200,
            error=None,
        )

    async def _eval(**kwargs):
        kwargs["probe_fn"] = _probe
        return await sl.evaluate_link_liveness_async(**kwargs)

    monkeypatch.setattr(
        "agent_bus_store.routes.wait.evaluate_link_liveness_async",
        _eval,
    )
    with TestClient(_app(tmp_path)) as client:
        created = client.post(
            "/threads/with-turn",
            json={
                "slug": "fix6c-completed-null-unpinned",
                "from": "dispatch",
                "to": "cursor-sdk",
                "subject": "packet",
                "body": "brief",
                "lifecycle_state": "pending",
            },
        )
        assert created.status_code == 201
        thread_id = created.json()["thread"]["id"]
        for execution_id in (_FIX6C_E1, _FIX6C_E2):
            admit_dispatch(
                thread_id=thread_id,
                execution_id=execution_id,
                pipeline_id="cursor-sdk-generate",
            )
        old = (datetime.now(UTC) - timedelta(days=7)).strftime("%Y-%m-%dT%H:%M:%SZ")
        with connect() as conn:
            conn.execute(
                "UPDATE thread_dispatch_links SET linked_at = ? WHERE thread_id = ?",
                (old, thread_id),
            )
            conn.commit()
        resp = client.get(
            f"/threads/{thread_id}/wait"
            "?after_turn=1&wait=0&completion=first_reply_from"
            "&from_agent=cursor-sdk"
        )
        assert resp.status_code == 200
        body = resp.json()
        assert body["complete"] is False
        producers = {row["execution_id"]: row for row in body["producers"]}
        assert producers[_FIX6C_E1]["liveness_reason"] != "stream_dead_no_terminal"
        assert producers[_FIX6C_E2]["liveness_reason"] != "stream_dead_no_terminal"


def test_inc3_fix6c_completed_without_execution_id_holds_multi_link_pinned(
    tmp_path, monkeypatch
) -> None:
    """Pinned e1 with GIW completed sans execution_id stays in_flight (defect A, pinned)."""
    from datetime import UTC, datetime, timedelta

    from agent_bus_store import sdk_liveness as sl
    from agent_bus_store.db import admit_dispatch
    from agent_bus_store.db.connection import connect

    async def _probe(_thread_id: str) -> sl.ProbeResult:
        return sl.ProbeResult(
            payload={"status": "completed"},
            http_status=200,
            error=None,
        )

    async def _eval(**kwargs):
        kwargs["probe_fn"] = _probe
        return await sl.evaluate_link_liveness_async(**kwargs)

    monkeypatch.setattr(
        "agent_bus_store.routes.wait.evaluate_link_liveness_async",
        _eval,
    )
    with TestClient(_app(tmp_path)) as client:
        created = client.post(
            "/threads/with-turn",
            json={
                "slug": "fix6c-completed-null-pinned",
                "from": "dispatch",
                "to": "cursor-sdk",
                "subject": "packet",
                "body": "brief",
                "lifecycle_state": "pending",
            },
        )
        assert created.status_code == 201
        thread_id = created.json()["thread"]["id"]
        for execution_id in (_FIX6C_E1, _FIX6C_E2):
            admit_dispatch(
                thread_id=thread_id,
                execution_id=execution_id,
                pipeline_id="cursor-sdk-generate",
            )
        old = (datetime.now(UTC) - timedelta(days=7)).strftime("%Y-%m-%dT%H:%M:%SZ")
        with connect() as conn:
            conn.execute(
                "UPDATE thread_dispatch_links SET linked_at = ? WHERE thread_id = ?",
                (old, thread_id),
            )
            conn.commit()
        resp = client.get(
            f"/threads/{thread_id}/wait"
            "?after_turn=1&wait=0&completion=first_reply_from"
            f"&from_agent=cursor-sdk&execution_id={_FIX6C_E1}"
        )
        assert resp.status_code == 200
        body = resp.json()
        assert body["complete"] is False
        assert body["producer"]["execution_id"] == _FIX6C_E1
        assert body["producer"]["liveness_reason"] != "stream_dead_no_terminal"


def test_inc3_fix6c_running_other_execution_stale_heartbeat_holds_e1_unpinned(
    tmp_path, monkeypatch
) -> None:
    """Running e2 with stale heartbeat must not release still-running e1 (defect B)."""
    from datetime import UTC, datetime, timedelta

    from agent_bus_store import sdk_liveness as sl
    from agent_bus_store.db import admit_dispatch
    from agent_bus_store.db.connection import connect

    stale_hb = (datetime.now(UTC) - timedelta(hours=24)).strftime("%Y-%m-%dT%H:%M:%SZ")

    async def _probe(_thread_id: str) -> sl.ProbeResult:
        return sl.ProbeResult(
            payload={
                "status": "running",
                "execution_id": _FIX6C_E2,
                "last_heartbeat_at": stale_hb,
            },
            http_status=200,
            error=None,
        )

    async def _eval(**kwargs):
        kwargs["probe_fn"] = _probe
        return await sl.evaluate_link_liveness_async(**kwargs)

    monkeypatch.setattr(
        "agent_bus_store.routes.wait.evaluate_link_liveness_async",
        _eval,
    )
    with TestClient(_app(tmp_path)) as client:
        created = client.post(
            "/threads/with-turn",
            json={
                "slug": "fix6c-stale-other-exec",
                "from": "dispatch",
                "to": "cursor-sdk",
                "subject": "packet",
                "body": "brief",
                "lifecycle_state": "pending",
            },
        )
        assert created.status_code == 201
        thread_id = created.json()["thread"]["id"]
        for execution_id in (_FIX6C_E1, _FIX6C_E2):
            admit_dispatch(
                thread_id=thread_id,
                execution_id=execution_id,
                pipeline_id="cursor-sdk-generate",
            )
        old = (datetime.now(UTC) - timedelta(days=7)).strftime("%Y-%m-%dT%H:%M:%SZ")
        with connect() as conn:
            conn.execute(
                "UPDATE thread_dispatch_links SET linked_at = ? WHERE thread_id = ?",
                (old, thread_id),
            )
            conn.commit()
        resp = client.get(
            f"/threads/{thread_id}/wait"
            "?after_turn=1&wait=0&completion=first_reply_from"
            "&from_agent=cursor-sdk"
        )
        assert resp.status_code == 200
        body = resp.json()
        assert body["complete"] is False
        producers = {row["execution_id"]: row for row in body["producers"]}
        assert producers[_FIX6C_E1]["liveness_reason"] != "stream_dead_no_terminal"


def test_inc3_fix6c_completed_names_e1_releases_and_reply_completes_wait(
    tmp_path, monkeypatch
) -> None:
    """Completed probe naming e1 releases e1; a later closeout still completes the wait."""
    from datetime import UTC, datetime, timedelta

    from agent_bus_store import sdk_liveness as sl
    from agent_bus_store.db import admit_dispatch
    from agent_bus_store.db.connection import connect

    async def _probe(_thread_id: str) -> sl.ProbeResult:
        return sl.ProbeResult(
            payload={"status": "completed", "execution_id": _FIX6C_E1},
            http_status=200,
            error=None,
        )

    async def _eval(**kwargs):
        kwargs["probe_fn"] = _probe
        return await sl.evaluate_link_liveness_async(**kwargs)

    monkeypatch.setattr(
        "agent_bus_store.routes.wait.evaluate_link_liveness_async",
        _eval,
    )
    with TestClient(_app(tmp_path)) as client:
        created = client.post(
            "/threads/with-turn",
            json={
                "slug": "fix6c-completed-e1-release",
                "from": "dispatch",
                "to": "cursor-sdk",
                "subject": "packet",
                "body": "brief",
                "lifecycle_state": "pending",
            },
        )
        assert created.status_code == 201
        thread_id = created.json()["thread"]["id"]
        for execution_id in (_FIX6C_E1, _FIX6C_E2):
            admit_dispatch(
                thread_id=thread_id,
                execution_id=execution_id,
                pipeline_id="cursor-sdk-generate",
            )
        now_s = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        old = (datetime.now(UTC) - timedelta(days=7)).strftime("%Y-%m-%dT%H:%M:%SZ")
        with connect() as conn:
            conn.execute(
                "UPDATE thread_dispatch_links SET linked_at = ? WHERE thread_id = ?",
                (old, thread_id),
            )
            conn.execute(
                "UPDATE thread_dispatch_links SET terminal_status = 'completed', "
                "delivery_at = ? WHERE execution_id = ?",
                (now_s, _FIX6C_E2),
            )
            conn.commit()
        client.post(
            "/turns",
            json={
                "thread": thread_id,
                "from": "cursor-sdk",
                "to": "dispatch",
                "subject": f"cursor-sdk CLOSEOUT {_FIX6C_E2[:8]}",
                "body": "status: complete\nlanded.",
                "after_turn": 1,
            },
        )
        resp = client.get(
            f"/threads/{thread_id}/wait"
            "?after_turn=1&wait=0&completion=first_reply_from"
            "&from_agent=cursor-sdk"
        )
        assert resp.status_code == 200
        body = resp.json()
        assert body["complete"] is True
        producers = {row["execution_id"]: row for row in body["producers"]}
        assert producers[_FIX6C_E1]["liveness_reason"] == "stream_dead_no_terminal"
