"""Continue-path send honors tags via add_tags (todo:agent-bus-send-tags-honored)."""

from __future__ import annotations

import pytest
from agent_bus_store import create_app
from agent_bus_store.auth import require_token
from agent_bus_store.enrollment_guard import ENROLLMENT_TAG
from fastapi.testclient import TestClient


def _client(tmp_path, monkeypatch: pytest.MonkeyPatch | None = None) -> TestClient:
    cortex_root = tmp_path / "cortex-files"
    cortex_root.mkdir(exist_ok=True)
    if monkeypatch is not None:
        monkeypatch.setenv("CORTEX_FILES_ROOT", str(cortex_root))
        monkeypatch.setenv("AGENT_BUS_DB_PATH", str(tmp_path / "bus.db"))
        import cortex_store.dispatch_ops._thread_sidecar as sidecar_mod

        monkeypatch.setattr(sidecar_mod, "_FILES_ROOT", cortex_root)
    app = create_app(db_path=str(tmp_path / "bus.db"))
    app.dependency_overrides[require_token] = lambda: None
    return TestClient(app)


def _sidecar_files(cortex_root, thread_id: str) -> list:
    sidecar_dir = cortex_root / "notes/system/threads"
    if not sidecar_dir.is_dir():
        return []
    return list(sidecar_dir.glob(f"{thread_id}-*.md"))


def _mint_thread(
    client: TestClient, *, slug: str, tags: list[str] | None = None
) -> str:
    payload: dict = {
        "new_slug": slug,
        "from": "cursor",
        "to": "web-anthropic",
        "subject": "bootstrap",
        "body": "bootstrap",
    }
    if tags is not None:
        payload["tags"] = tags
    created = client.post("/threads/send", json=payload)
    assert created.status_code == 201, created.text
    return created.json()["thread"]["id"]


def _turn_count(client: TestClient, thread_id: str) -> int:
    return len(client.get("/turns", params={"thread": thread_id}).json()["turns"])


def test_continue_send_additive_tags_on_thread_and_response(tmp_path) -> None:
    with _client(tmp_path) as client:
        thread_id = _mint_thread(client, slug="send-tags-continue")
        posted = client.post(
            "/threads/send",
            json={
                "thread": thread_id,
                "from": "cursor",
                "to": "web-anthropic",
                "subject": "tag probe",
                "body": "apply tags on continue",
                "tags": ["PROBE:Send-Tags-A", "probe:send-tags-a"],
            },
        )
        assert posted.status_code == 201, posted.text
        body = posted.json()
        assert "probe:send-tags-a" in body["thread"]["tags"]
        detail = client.get(f"/threads/{thread_id}")
        assert detail.status_code == 200, detail.text
        assert "probe:send-tags-a" in detail.json()["tags"]


def test_continue_send_empty_tags_leaves_prior(tmp_path) -> None:
    with _client(tmp_path) as client:
        thread_id = _mint_thread(client, slug="send-tags-empty", tags=["keep:me"])
        before = client.get(f"/threads/{thread_id}").json()["tags"]
        posted = client.post(
            "/threads/send",
            json={
                "thread": thread_id,
                "from": "cursor",
                "to": "web-anthropic",
                "subject": "no tag change",
                "body": "continue without tags",
                "tags": [],
            },
        )
        assert posted.status_code == 201, posted.text
        after = client.get(f"/threads/{thread_id}").json()["tags"]
        assert after == before
        assert "keep:me" in after


def test_continue_send_unknown_role_matches_update_thread_add_tags(tmp_path) -> None:
    with _client(tmp_path) as client:
        thread_id = _mint_thread(client, slug="send-tags-refuse")
        via_patch = client.patch(
            f"/threads/{thread_id}",
            json={"add_tags": ["role:monitor"]},
        )
        via_send = client.post(
            "/threads/send",
            json={
                "thread": thread_id,
                "from": "cursor",
                "to": "web-anthropic",
                "subject": "bad role on send",
                "body": "should refuse before turn insert",
                "tags": ["role:monitor"],
            },
        )
        assert via_patch.status_code == 422, via_patch.text
        assert via_send.status_code == 422, via_send.text
        patch_detail = via_patch.json()["detail"]
        send_detail = via_send.json()["detail"]
        assert patch_detail.get("reason") == send_detail.get("reason")


def test_continue_send_refused_tags_does_not_create_turn(tmp_path) -> None:
    with _client(tmp_path) as client:
        thread_id = _mint_thread(client, slug="send-tags-no-orphan")
        turns_before = _turn_count(client, thread_id)
        refused = client.post(
            "/threads/send",
            json={
                "thread": thread_id,
                "from": "cursor",
                "to": "web-anthropic",
                "subject": "gate before insert",
                "body": "tags must fail before create_turn",
                "tags": ["role:monitor"],
            },
        )
        assert refused.status_code == 422, refused.text
        assert _turn_count(client, thread_id) == turns_before


def test_new_slug_send_tags_still_set_at_mint(tmp_path) -> None:
    with _client(tmp_path) as client:
        thread_id = _mint_thread(
            client,
            slug="send-tags-new-slug",
            tags=["probe:mint-tag"],
        )
        detail = client.get(f"/threads/{thread_id}")
        assert detail.status_code == 200
        assert "probe:mint-tag" in detail.json()["tags"]


def test_continue_send_sidecar_honors_tags_before_sidecar_write(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cortex_root = tmp_path / "cortex-files"
    with _client(tmp_path, monkeypatch) as client:
        thread_id = _mint_thread(client, slug="send-tags-sidecar-honor")
        turns_before = _turn_count(client, thread_id)
        posted = client.post(
            "/threads/send",
            json={
                "thread": thread_id,
                "from": "cursor",
                "to": "web-anthropic",
                "subject": "sidecar + tags",
                "body": "brief",
                "sidecar_content": "## probe\n\ntagged sidecar",
                "tags": ["probe:sidecar-send-tag"],
            },
        )
        assert posted.status_code == 201, posted.text
        body = posted.json()
        assert body["send_path"] == "continue"
        assert "probe:sidecar-send-tag" in body["thread"]["tags"]
        assert _turn_count(client, thread_id) == turns_before + 1
        assert len(_sidecar_files(cortex_root, thread_id)) == 1


def test_continue_send_sidecar_refused_tags_no_turn_no_sidecar_file(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cortex_root = tmp_path / "cortex-files"
    with _client(tmp_path, monkeypatch) as client:
        thread_id = _mint_thread(client, slug="send-tags-sidecar-refuse")
        turns_before = _turn_count(client, thread_id)
        refused = client.post(
            "/threads/send",
            json={
                "thread": thread_id,
                "from": "cursor",
                "to": "web-anthropic",
                "subject": "bad tag before sidecar",
                "body": "must refuse before sidecar write",
                "sidecar_content": "## orphan risk\n\nshould not exist",
                "tags": ["role:monitor"],
            },
        )
        assert refused.status_code == 422, refused.text
        assert _turn_count(client, thread_id) == turns_before
        assert _sidecar_files(cortex_root, thread_id) == []


def test_continue_send_charter_runner_without_flag_refused_like_add_tags(
    tmp_path,
) -> None:
    with _client(tmp_path) as client:
        thread_id = _mint_thread(client, slug="send-tags-charter-refuse")
        via_patch = client.patch(
            f"/threads/{thread_id}",
            json={"add_tags": [ENROLLMENT_TAG]},
        )
        via_send = client.post(
            "/threads/send",
            json={
                "thread": thread_id,
                "from": "cursor",
                "to": "web-anthropic",
                "subject": "charter without flag",
                "body": "enrollment gate",
                "tags": [ENROLLMENT_TAG],
            },
        )
        assert via_patch.status_code == 422, via_patch.text
        assert via_send.status_code == 422, via_send.text
        assert via_patch.json()["detail"].get("reason") == via_send.json()[
            "detail"
        ].get("reason")


def test_continue_send_charter_runner_with_flag_applied(tmp_path) -> None:
    with _client(tmp_path) as client:
        thread_id = _mint_thread(client, slug="send-tags-charter-ok")
        posted = client.post(
            "/threads/send",
            json={
                "thread": thread_id,
                "from": "cursor",
                "to": "web-anthropic",
                "subject": "charter enroll",
                "body": "with dual-key",
                "tags": [ENROLLMENT_TAG],
                "enroll_charter_runner": True,
            },
        )
        assert posted.status_code == 201, posted.text
        assert ENROLLMENT_TAG in posted.json()["thread"]["tags"]
