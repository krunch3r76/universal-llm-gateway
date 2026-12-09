"""Continue-path send idempotency + classify-by-key read (inc7)."""

from __future__ import annotations

import sqlite3
import threading
import time
from pathlib import Path
from unittest.mock import patch

import agent_bus_store.db.send_idempotency as send_idem_mod
import agent_bus_store.db.turns as turns_mod
from agent_bus_store import create_app
from agent_bus_store.auth import require_token
from agent_bus_store.db.send_idempotency import (
    SEND_IDEM_PLACEHOLDER_TURN_ID,
    body_sha256,
)
from fastapi.testclient import TestClient

_SDK_CLOSEOUT_SUBJECT = "cursor-sdk CLOSEOUT inc7-fix2-keyed-dedupe-test-dispatch"


def _client(tmp_path) -> TestClient:
    app = create_app(db_path=str(tmp_path / "bus.db"))
    app.dependency_overrides[require_token] = lambda: None
    return TestClient(app)


def _placeholder_key_rows(db_path: Path) -> int:
    with sqlite3.connect(db_path) as conn:
        row = conn.execute(
            "SELECT COUNT(*) FROM send_idempotency_keys WHERE turn_id = ?",
            (SEND_IDEM_PLACEHOLDER_TURN_ID,),
        ).fetchone()
        return int(row[0])


def _open_thread(client: TestClient) -> str:
    created = client.post(
        "/threads/send",
        json={
            "new_slug": "continue-idem-base",
            "from": "cursor",
            "to": "web-anthropic",
            "subject": "bootstrap",
            "body": "bootstrap",
        },
    )
    assert created.status_code == 201, created.text
    return created.json()["thread"]["id"]


def test_continue_send_idempotency_replay_single_turn(tmp_path) -> None:
    with _client(tmp_path) as client:
        thread_id = _open_thread(client)
        key = "continue-idem-key-abcdef12"
        payload = {
            "thread": thread_id,
            "from": "cursor",
            "to": "web-anthropic",
            "subject": "work",
            "body": "payload-body",
            "idempotency_key": key,
        }
        first = client.post("/threads/send", json=payload)
        second = client.post("/threads/send", json=payload)
        assert first.status_code == 201, first.text
        assert second.status_code == 200, second.text
        assert second.json().get("idempotent_replay") is True
        turns = client.get("/turns", params={"thread": thread_id}).json()["turns"]
        assert len(turns) == 2


def test_read_idempotency_key_landed_with_digest(tmp_path) -> None:
    with _client(tmp_path) as client:
        thread_id = _open_thread(client)
        key = "read-by-key-landed-abcdef12"
        body = "classified-body"
        posted = client.post(
            "/threads/send",
            json={
                "thread": thread_id,
                "from": "cursor",
                "to": "web-anthropic",
                "subject": "s",
                "body": body,
                "idempotency_key": key,
            },
        )
        assert posted.status_code == 201, posted.text
        read = client.get("/turns/by-number", params={"idempotency_key": key})
        assert read.status_code == 200, read.text
        payload = read.json()
        assert payload["turn"]["body"] == body
        assert payload["data"]["body_sha256"] == body_sha256(body)


def test_read_idempotency_key_not_landed(tmp_path) -> None:
    with _client(tmp_path) as client:
        key = "never-written-key-abcdef1"
        read = client.get("/turns/by-number", params={"idempotency_key": key})
        assert read.status_code == 404, read.text
        detail = read.json()["detail"]
        assert isinstance(detail, str)
        assert "no write is recorded" in detail.lower()


def test_continue_idempotency_different_body_replays_first_turn(tmp_path) -> None:
    """Same key + different body replays the first turn (create_thread parity)."""
    with _client(tmp_path) as client:
        thread_id = _open_thread(client)
        key = "diff-body-key-abcdefghij12"
        first = client.post(
            "/threads/send",
            json={
                "thread": thread_id,
                "from": "cursor",
                "to": "web-anthropic",
                "subject": "s",
                "body": "first-body",
                "idempotency_key": key,
            },
        )
        assert first.status_code == 201, first.text
        first_turn_id = first.json()["turn"]["id"]
        second = client.post(
            "/threads/send",
            json={
                "thread": thread_id,
                "from": "cursor",
                "to": "web-anthropic",
                "subject": "s",
                "body": "other-body",
                "idempotency_key": key,
            },
        )
        assert second.status_code == 200, second.text
        assert second.json().get("idempotent_replay") is True
        assert second.json()["turn"]["id"] == first_turn_id
        read = client.get("/turns/by-number", params={"idempotency_key": key})
        assert read.status_code == 200, read.text
        assert read.json()["turn"]["body"] == "first-body"
        assert read.json()["data"]["body_sha256"] == body_sha256("first-body")
        turns = client.get("/turns", params={"thread": thread_id}).json()["turns"]
        assert len(turns) == 2


def test_new_slug_idempotency_different_body_replays_first_turn(tmp_path) -> None:
    """Residual: new_slug/create path replays turn 1 without body-equality enforcement."""
    with _client(tmp_path) as client:
        key = "new-slug-replay-body-key12"
        slug = "idem-slug-body-replay"
        first = client.post(
            "/threads/send",
            json={
                "new_slug": slug,
                "from": "cursor",
                "to": "web-anthropic",
                "subject": "s",
                "body": "first",
                "idempotency_key": key,
            },
        )
        assert first.status_code == 201, first.text
        second = client.post(
            "/threads/send",
            json={
                "new_slug": slug,
                "from": "cursor",
                "to": "web-anthropic",
                "subject": "s",
                "body": "different",
                "idempotency_key": key,
            },
        )
        assert second.status_code == 200, second.text
        assert second.json().get("idempotent_replay") is True
        read = client.get("/turns/by-number", params={"idempotency_key": key})
        assert read.status_code == 200, read.text
        assert read.json()["turn"]["body"] == "first"
        assert read.json()["data"]["body_sha256"] == body_sha256("first")


def test_continue_keyed_send_finalize_failure_leaves_no_turn_nor_key(tmp_path) -> None:
    """Failure before commit rolls back both the turn row and the idempotency key."""
    original_finalize = send_idem_mod.finalize_send_idempotency_claim
    calls = {"n": 0}

    def flaky_finalize(conn, **kwargs):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("simulated failure before commit")
        return original_finalize(conn, **kwargs)

    app = create_app(db_path=str(tmp_path / "bus.db"))
    app.dependency_overrides[require_token] = lambda: None
    with TestClient(app, raise_server_exceptions=False) as client:
        thread_id = _open_thread(client)
        key = "rollback-key-abcdef1234"
        with patch.object(
            send_idem_mod,
            "finalize_send_idempotency_claim",
            side_effect=flaky_finalize,
        ):
            failed = client.post(
                "/threads/send",
                json={
                    "thread": thread_id,
                    "from": "cursor",
                    "to": "web-anthropic",
                    "subject": "s",
                    "body": "once",
                    "idempotency_key": key,
                },
            )
        assert failed.status_code == 500, failed.text
        turns = client.get("/turns", params={"thread": thread_id}).json()["turns"]
        assert len(turns) == 1
        read = client.get("/turns/by-number", params={"idempotency_key": key})
        assert read.status_code == 404, read.text
        retry = client.post(
            "/threads/send",
            json={
                "thread": thread_id,
                "from": "cursor",
                "to": "web-anthropic",
                "subject": "s",
                "body": "once",
                "idempotency_key": key,
            },
        )
        assert retry.status_code == 201, retry.text
        turns_after = client.get("/turns", params={"thread": thread_id}).json()["turns"]
        assert len(turns_after) == 2


def test_continue_idempotency_key_concurrent_replay_single_turn(tmp_path) -> None:
    """Two parallel continue sends with the same key must leave exactly one new turn."""
    gate = threading.Event()
    release = threading.Event()
    original_insert = turns_mod.insert_turn

    def gated_insert(*args, **kwargs):
        if kwargs.get("send_idempotency_key"):
            if not gate.is_set():
                gate.set()
                assert release.wait(timeout=10)
        return original_insert(*args, **kwargs)

    with _client(tmp_path) as client_a:
        thread_id = _open_thread(client_a)
        client_b = _client(tmp_path)
        key = "concurrent-continue-key-ab12"
        payload = {
            "thread": thread_id,
            "from": "cursor",
            "to": "web-anthropic",
            "subject": "s",
            "body": "parallel-body",
            "idempotency_key": key,
        }
        statuses: list[int] = []
        turn_ids: list[int] = []

        def post_once(client: TestClient) -> None:
            resp = client.post("/threads/send", json=payload)
            statuses.append(resp.status_code)
            if resp.status_code in (200, 201):
                turn_ids.append(resp.json()["turn"]["id"])

        try:
            with patch.object(turns_mod, "insert_turn", side_effect=gated_insert):
                t1 = threading.Thread(target=post_once, args=(client_a,))
                t2 = threading.Thread(target=post_once, args=(client_b,))
                t1.start()
                assert gate.wait(timeout=5)
                t2.start()
                time.sleep(0.05)
                release.set()
                t1.join(timeout=15)
                t2.join(timeout=15)

            turns = client_a.get("/turns", params={"thread": thread_id}).json()["turns"]
            assert len(turns) == 2
            assert len(set(turn_ids)) == 1
            assert sorted(statuses) == [200, 201]
        finally:
            client_b.close()


def test_thread_mint_key_on_continue_replays_turn_one(tmp_path) -> None:
    """A thread-mint idempotency key answers as replay on continue send, not a conflict."""
    with _client(tmp_path) as client:
        key = "mint-key-continue-replay1"
        mint = client.post(
            "/threads/send",
            json={
                "new_slug": "mint-for-continue-idem",
                "from": "cursor",
                "to": "web-anthropic",
                "subject": "s",
                "body": "mint-body",
                "idempotency_key": key,
            },
        )
        assert mint.status_code == 201, mint.text
        thread_id = mint.json()["thread"]["id"]
        replay = client.post(
            "/threads/send",
            json={
                "thread": thread_id,
                "from": "cursor",
                "to": "web-anthropic",
                "subject": "s2",
                "body": "different-continue",
                "idempotency_key": key,
            },
        )
        assert replay.status_code == 200, replay.text
        assert replay.json().get("idempotent_replay") is True
        assert replay.json()["turn"]["turn_number"] == 1
        assert replay.json()["thread"]["id"] == thread_id
        read = client.get("/turns/by-number", params={"idempotency_key": key})
        assert read.status_code == 200, read.text
        assert read.json()["turn"]["body"] == "mint-body"


def test_keyed_notice_closeout_dedupe_persists_key_row(tmp_path) -> None:
    """Keyed send resolved by notice-closeout dedupe must finalize the key row (F1/F2)."""
    db_path = tmp_path / "bus.db"
    with _client(tmp_path) as client:
        thread_id = _open_thread(client)
        closeout_body = "TYPE: CLOSEOUT\nstatus: complete\n"
        unkeyed = client.post(
            "/threads/send",
            json={
                "thread": thread_id,
                "from": "cursor-sdk",
                "to": "all",
                "subject": _SDK_CLOSEOUT_SUBJECT,
                "body": closeout_body,
            },
        )
        assert unkeyed.status_code == 201, unkeyed.text
        key = "closeout-dedupe-key-abcdef12"
        keyed = client.post(
            "/threads/send",
            json={
                "thread": thread_id,
                "from": "cursor-sdk",
                "to": "all",
                "subject": _SDK_CLOSEOUT_SUBJECT,
                "body": closeout_body,
                "idempotency_key": key,
            },
        )
        assert keyed.status_code == 200, keyed.text
        assert keyed.json().get("idempotent_replay") is True
        read = client.get("/turns/by-number", params={"idempotency_key": key})
        assert read.status_code == 200, read.text
        retry = client.post(
            "/threads/send",
            json={
                "thread": thread_id,
                "from": "cursor-sdk",
                "to": "all",
                "subject": _SDK_CLOSEOUT_SUBJECT,
                "body": closeout_body,
                "idempotency_key": key,
            },
        )
        assert retry.status_code == 200, retry.text
        assert _placeholder_key_rows(db_path) == 0


def test_get_turn_selector_errors_match_master(tmp_path) -> None:
    with _client(tmp_path) as client:
        conflict = client.get(
            "/turns/by-number",
            params={
                "idempotency_key": "selector-conflict-key12",
                "thread": "1",
                "turn_number": "1",
            },
        )
        assert conflict.status_code == 422, conflict.text
        assert conflict.json()["detail"]["code"] == "get_turn_selector_conflict"

        missing = client.get("/turns/by-number")
        assert missing.status_code == 422, missing.text
        detail = missing.json()["detail"]
        assert isinstance(detail, list)
        locs = {tuple(item["loc"]) for item in detail}
        assert ("query", "thread") in locs
        assert ("query", "turn_number") in locs


def test_keyed_replay_same_thread_after_close_stays_closed(tmp_path) -> None:
    """G2: a keyed replay after close=true must not reopen the thread."""
    with _client(tmp_path) as client:
        thread_id = _open_thread(client)
        key = "closed-stays-closed-key-ab12"
        first = client.post(
            "/threads/send",
            json={
                "thread": thread_id,
                "from": "cursor",
                "to": "web-anthropic",
                "subject": "final",
                "body": "BODY-A",
                "idempotency_key": key,
                "close": True,
            },
        )
        assert first.status_code == 201, first.text
        assert first.json()["thread"]["status"] == "closed"
        replay = client.post(
            "/threads/send",
            json={
                "thread": thread_id,
                "from": "cursor",
                "to": "web-anthropic",
                "subject": "final",
                "body": "BODY-B",
                "idempotency_key": key,
            },
        )
        assert replay.status_code == 200, replay.text
        assert replay.json().get("idempotent_replay") is True
        assert replay.json()["thread"]["status"] == "closed"
        read = client.get("/turns/by-number", params={"idempotency_key": key})
        assert read.status_code == 200, read.text
        assert read.json()["turn"]["body"] == "BODY-A"
        assert read.json()["data"]["body_sha256"] == body_sha256("BODY-A")
        with sqlite3.connect(tmp_path / "bus.db") as conn:
            status = conn.execute(
                "SELECT status FROM threads WHERE id = ?", (thread_id,)
            ).fetchone()[0]
        assert status == "closed"


def test_keyed_cross_thread_replay_on_closed_thread_stays_closed(tmp_path) -> None:
    """G2: replaying a landed key onto another closed thread must not reopen it."""
    with _client(tmp_path) as client:
        key = "cross-closed-replay-key-ab12"
        mint = client.post(
            "/threads/send",
            json={
                "new_slug": "mint-for-closed-cross",
                "from": "cursor",
                "to": "web-anthropic",
                "subject": "mint",
                "body": "mint-body",
                "idempotency_key": key,
            },
        )
        assert mint.status_code == 201, mint.text
        closed_thread = _open_thread(client)
        closed_turn = client.post(
            "/threads/send",
            json={
                "thread": closed_thread,
                "from": "cursor",
                "to": "web-anthropic",
                "subject": "close-me",
                "body": "x",
                "close": True,
            },
        )
        assert closed_turn.status_code == 201, closed_turn.text
        assert closed_turn.json()["thread"]["status"] == "closed"
        replay = client.post(
            "/threads/send",
            json={
                "thread": closed_thread,
                "from": "cursor",
                "to": "web-anthropic",
                "subject": "continue",
                "body": "different",
                "idempotency_key": key,
            },
        )
        assert replay.status_code == 200, replay.text
        assert replay.json().get("idempotent_replay") is True
        with sqlite3.connect(tmp_path / "bus.db") as conn:
            row = conn.execute(
                "SELECT status FROM threads WHERE id = ?", (closed_thread,)
            ).fetchone()
        assert row[0] == "closed"


def test_keyed_cross_thread_replay_on_admitted_thread_unchanged_lifecycle(
    tmp_path,
) -> None:
    """G2: replaying a landed key onto an admitted thread must not activate it."""
    db_path = tmp_path / "bus.db"
    with _client(tmp_path) as client:
        key = "cross-admitted-replay-key-ab1"
        mint = client.post(
            "/threads/send",
            json={
                "new_slug": "mint-for-admitted-cross",
                "from": "cursor",
                "to": "web-anthropic",
                "subject": "mint",
                "body": "mint-body",
                "idempotency_key": key,
            },
        )
        assert mint.status_code == 201, mint.text
        admitted_thread = _open_thread(client)
        with sqlite3.connect(db_path) as conn:
            conn.execute(
                "UPDATE threads SET bus_lifecycle_state = 'admitted' WHERE id = ?",
                (admitted_thread,),
            )
        replay = client.post(
            "/threads/send",
            json={
                "thread": admitted_thread,
                "from": "cursor",
                "to": "web-anthropic",
                "subject": "continue",
                "body": "should-not-activate",
                "idempotency_key": key,
            },
        )
        assert replay.status_code == 200, replay.text
        assert replay.json().get("idempotent_replay") is True
        with sqlite3.connect(db_path) as conn:
            lifecycle = conn.execute(
                "SELECT bus_lifecycle_state FROM threads WHERE id = ?",
                (admitted_thread,),
            ).fetchone()[0]
        assert lifecycle == "admitted"


def test_duplicate_closeout_finalize_records_existing_turn_digest(tmp_path) -> None:
    """A new key resolved by notice-closeout must store the existing turn's digest."""
    with _client(tmp_path) as client:
        thread_id = _open_thread(client)
        closeout_body = "TYPE: CLOSEOUT\nstatus: complete\n"
        unkeyed = client.post(
            "/threads/send",
            json={
                "thread": thread_id,
                "from": "cursor-sdk",
                "to": "all",
                "subject": _SDK_CLOSEOUT_SUBJECT,
                "body": closeout_body,
            },
        )
        assert unkeyed.status_code == 201, unkeyed.text
        key = "closeout-dedupe-digest-key-ab12"
        keyed = client.post(
            "/threads/send",
            json={
                "thread": thread_id,
                "from": "cursor-sdk",
                "to": "all",
                "subject": _SDK_CLOSEOUT_SUBJECT,
                "body": "TYPE: CLOSEOUT\nstatus: complete\nDIFFERENT\n",
                "idempotency_key": key,
            },
        )
        assert keyed.status_code == 200, keyed.text
        assert keyed.json().get("idempotent_replay") is True
        read = client.get("/turns/by-number", params={"idempotency_key": key})
        assert read.status_code == 200, read.text
        assert read.json()["turn"]["body"] == closeout_body
        assert read.json()["data"]["body_sha256"] == body_sha256(closeout_body)


def test_cross_thread_key_replay_names_turn_thread(tmp_path) -> None:
    """Replay for a mint key must describe the turn's thread, not the request thread (F4)."""
    with _client(tmp_path) as client:
        key = "cross-thread-replay-key-ab12"
        mint = client.post(
            "/threads/send",
            json={
                "new_slug": "idem-mint-cross-thread",
                "from": "cursor",
                "to": "web-anthropic",
                "subject": "mint",
                "body": "mint-only",
                "idempotency_key": key,
            },
        )
        assert mint.status_code == 201, mint.text
        mint_thread_id = mint.json()["thread"]["id"]
        other_thread_id = _open_thread(client)
        assert other_thread_id != mint_thread_id
        replay = client.post(
            "/threads/send",
            json={
                "thread": other_thread_id,
                "from": "cursor",
                "to": "web-anthropic",
                "subject": "continue",
                "body": "should-replay-mint",
                "idempotency_key": key,
            },
        )
        assert replay.status_code == 200, replay.text
        assert replay.json().get("idempotent_replay") is True
        assert replay.json()["thread"]["id"] == mint_thread_id
        assert replay.json()["turn"]["thread"] == mint_thread_id
