"""HTTP routes for hop export listing and latest resolution."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from cursor_bridge.cortex_transcript_temp import hop_export_rel

pytestmark = pytest.mark.offline

_SID = "dddddddd-dddd-dddd-dddd-dddddddddddd"


def _export_dir(root: Path) -> Path:
    d = root / hop_export_rel()
    d.mkdir(parents=True, exist_ok=True)
    return d


def _touch(
    root: Path,
    mailbox: str,
    ts: int,
    session: str = _SID,
    *,
    meta_mailbox: str | None = "25759",
) -> None:
    body: dict = {"messages": []}
    if meta_mailbox is not None:
        body["meta"] = {"mailbox": meta_mailbox}
    name = f"{mailbox}-{ts}-current_{session}.json"
    (_export_dir(root) / name).write_text(json.dumps(body) + "\n", encoding="utf-8")


def _assert_no_host_paths(payload: object, forbidden: str) -> None:
    text = json.dumps(payload)
    assert forbidden not in text
    assert "/mnt/torus" not in text


@pytest.fixture()
def client_and_root(
    cortex_client: TestClient,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[TestClient, Path]:
    monkeypatch.setenv("CORTEX_FILES_ROOT", str(tmp_path))
    return cortex_client, tmp_path


def test_list_200_with_rows(client_and_root: tuple[TestClient, Path]) -> None:
    client, root = client_and_root
    _touch(root, "25759", 1)
    _touch(root, "25759", 2, "eeeeeeee-eeee-eeee-eeee-eeeeeeeeeeee")
    resp = client.get("/hop-exports", params={"mailbox": "25759"})
    assert resp.status_code == 200
    data = resp.json()
    assert data["ok"] is True
    assert data["mailbox"] == "25759"
    assert len(data["exports"]) == 2
    assert data["exports"][0]["ts"] < data["exports"][1]["ts"]
    _assert_no_host_paths(data, str(root))


def test_list_200_empty(client_and_root: tuple[TestClient, Path]) -> None:
    client, root = client_and_root
    _export_dir(root)
    resp = client.get("/hop-exports", params={"mailbox": "25759"})
    assert resp.status_code == 200
    assert resp.json()["exports"] == []
    _assert_no_host_paths(resp.json(), str(root))


def test_list_503_dir_missing(client_and_root: tuple[TestClient, Path]) -> None:
    client, root = client_and_root
    resp = client.get("/hop-exports", params={"mailbox": "25759"})
    assert resp.status_code == 503
    detail = resp.json()["detail"]
    assert detail["code"] == "hop_exports_dir_missing"
    assert detail["source"] == "cortex-api"
    assert detail["retryable"] is False
    assert detail["data"]["path"] == "tmp/cursor-transcripts"
    _assert_no_host_paths(resp.json(), str(root))


def test_mailbox_required_empty_and_absent(client_and_root: tuple[TestClient, Path]) -> None:
    client, root = client_and_root
    _export_dir(root)
    for params in [{}, {"mailbox": ""}]:
        resp = client.get("/hop-exports", params=params)
        assert resp.status_code == 422
        detail = resp.json()["detail"]
        assert detail["code"] == "mailbox_required"


def test_mailbox_invalid_422(client_and_root: tuple[TestClient, Path]) -> None:
    client, root = client_and_root
    _export_dir(root)
    resp = client.get("/hop-exports", params={"mailbox": "abc"})
    assert resp.status_code == 422
    assert resp.json()["detail"]["code"] == "mailbox_invalid"


def test_latest_200(client_and_root: tuple[TestClient, Path]) -> None:
    client, root = client_and_root
    _touch(root, "25759", 1)
    _touch(root, "25759", 5)
    resp = client.get("/hop-exports/latest", params={"mailbox": "25759"})
    assert resp.status_code == 200
    assert resp.json()["export"]["ts"] == 5


def test_latest_404_none(client_and_root: tuple[TestClient, Path]) -> None:
    client, root = client_and_root
    _export_dir(root)
    resp = client.get("/hop-exports/latest", params={"mailbox": "25759"})
    assert resp.status_code == 404
    assert resp.json()["detail"]["code"] == "hop_exports_none"


def test_latest_409_tie(client_and_root: tuple[TestClient, Path]) -> None:
    client, root = client_and_root
    ts = 99
    _touch(root, "25759", ts, _SID)
    _touch(root, "25759", ts, "ffffffff-ffff-ffff-ffff-ffffffffffff")
    resp = client.get("/hop-exports/latest", params={"mailbox": "25759"})
    assert resp.status_code == 409
    detail = resp.json()["detail"]
    assert detail["code"] == "hop_exports_latest_tie"
    assert detail["data"]["ts"] == ts
    assert len(detail["data"]["sessions"]) == 2


def test_latest_409_mailbox_mismatch(client_and_root: tuple[TestClient, Path]) -> None:
    client, root = client_and_root
    _touch(root, "25759", 1, meta_mailbox="00001")
    resp = client.get("/hop-exports/latest", params={"mailbox": "25759"})
    assert resp.status_code == 409
    detail = resp.json()["detail"]
    assert detail["code"] == "hop_exports_latest_mailbox_mismatch"
    assert detail["data"]["reason"] == "mismatch"
    assert detail["data"]["found"] == "00001"
    assert detail["data"]["path"].startswith("tmp/cursor-transcripts/")
    assert detail["data"]["uri"].startswith("cortex://")


def test_openapi_paths_no_x_mcp(cortex_client: TestClient) -> None:
    paths = cortex_client.app.openapi()["paths"]
    for route in ("/hop-exports", "/hop-exports/latest"):
        assert route in paths
        get_op = paths[route]["get"]
        assert "responses" in get_op
        assert "x-mcp" not in get_op