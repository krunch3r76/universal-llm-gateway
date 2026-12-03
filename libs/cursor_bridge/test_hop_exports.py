"""Hop export listing and latest resolution (filename-derived)."""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from cursor_bridge.cortex_transcript_temp import (
    cortex_uri_for_out_path,
    default_hop_out_path,
    hop_export_rel,
    normalize_mailbox_id,
    write_transcript_json,
)
from cursor_bridge.hop_exports import (
    HopExportMailboxError,
    HopExportsDirMissingError,
    HopExportTieError,
    latest_hop_export,
    list_hop_exports,
)

pytestmark = pytest.mark.offline

_SID_A = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
_SID_B = "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb"
_SID_C = "cccccccc-cccc-cccc-cccc-cccccccccccc"


def _export_dir(root: Path) -> Path:
    d = root / hop_export_rel()
    d.mkdir(parents=True, exist_ok=True)
    return d


def _touch_hop(
    root: Path,
    mailbox: str,
    session: str,
    ts: int,
    *,
    body: dict | None = None,
) -> Path:
    name = f"{mailbox}-{ts}-current_{session}.json"
    path = _export_dir(root) / name
    if body is None:
        body = {
            "transcript_id": session,
            "meta": {"mailbox": mailbox, "message_count": 0},
            "messages": [],
        }
    path.write_text(json.dumps(body) + "\n", encoding="utf-8")
    return path


@pytest.fixture()
def files_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("CORTEX_FILES_ROOT", str(tmp_path))
    return tmp_path


def test_invalid_mailbox_before_filesystem(
    files_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _export_dir(files_root)

    def forbid_scandir(*_a: object, **_k: object) -> object:
        raise AssertionError("filesystem touched on invalid mailbox")

    monkeypatch.setattr(os, "scandir", forbid_scandir)
    with pytest.raises(ValueError, match="mailbox_required"):
        list_hop_exports("")
    with pytest.raises(ValueError, match="mailbox_invalid"):
        list_hop_exports("abc")


def test_dir_missing_raises(files_root: Path) -> None:
    with pytest.raises(HopExportsDirMissingError) as exc_info:
        list_hop_exports("25759")
    assert exc_info.value.rel == "tmp/cursor-transcripts"


def test_empty_dir_returns_empty(files_root: Path) -> None:
    _export_dir(files_root)
    assert list_hop_exports("25759") == []


def test_prefix_mailbox_not_matched(files_root: Path) -> None:
    _touch_hop(files_root, "25759", _SID_A, 1)
    assert list_hop_exports("25") == []


def test_decoy_mailbox_2575(files_root: Path) -> None:
    _touch_hop(files_root, "2575", _SID_A, 1)
    assert list_hop_exports("25759") == []


def test_leading_zero_mailbox(files_root: Path) -> None:
    _touch_hop(files_root, "025759", _SID_A, 1)
    assert list_hop_exports("25759") == []
    rows = list_hop_exports("025759")
    assert len(rows) == 1
    assert rows[0].mailbox == "025759"


def test_ignores_legacy_and_decoys(files_root: Path) -> None:
    d = _export_dir(files_root)
    (d / f"current_{_SID_A}.json").write_text("{}", encoding="utf-8")
    (d / f"25759-1-current_{_SID_A}.json.tmp-deadbeef").write_text("x")
    (d / f".lock.25759-2-current_{_SID_B}.json").write_text("x")
    _touch_hop(files_root, "25759", _SID_C, 3)
    rows = list_hop_exports("25759")
    assert len(rows) == 1
    assert rows[0].session == _SID_C


def test_uppercase_session_not_listed(files_root: Path) -> None:
    d = _export_dir(files_root)
    upper = "AAAAAAAA-AAAA-AAAA-AAAA-AAAAAAAAAAAA"
    (d / f"25759-1-current_{upper}.json").write_text("{}", encoding="utf-8")
    assert list_hop_exports("25759") == []


def test_numeric_ts_order(files_root: Path) -> None:
    _touch_hop(files_root, "25759", _SID_A, 999_999_999)
    _touch_hop(files_root, "25759", _SID_B, 1_700_000_123)
    rows = list_hop_exports("25759")
    assert [r.ts for r in rows] == [999_999_999, 1_700_000_123]
    assert rows[0].session == _SID_A


def test_equal_ts_sorted_by_session(files_root: Path) -> None:
    ts = 100
    _touch_hop(files_root, "25759", _SID_B, ts)
    _touch_hop(files_root, "25759", _SID_A, ts)
    rows = list_hop_exports("25759")
    assert [r.session for r in rows] == sorted([_SID_A, _SID_B])
    with pytest.raises(HopExportTieError) as tie:
        latest_hop_export("25759")
    assert tie.value.ts == ts
    assert set(tie.value.sessions) == {_SID_A, _SID_B}


def test_list_includes_invalid_json_body(files_root: Path) -> None:
    d = _export_dir(files_root)
    name = f"25759-9-current_{_SID_A}.json"
    (d / name).write_text("not json", encoding="utf-8")
    assert len(list_hop_exports("25759")) == 1


def test_latest_none_when_empty(files_root: Path) -> None:
    _export_dir(files_root)
    assert latest_hop_export("25759") is None


def test_latest_mailbox_mismatch(files_root: Path) -> None:
    _touch_hop(
        files_root,
        "25759",
        _SID_A,
        1,
        body={
            "meta": {"mailbox": "99999"},
            "messages": [],
        },
    )
    with pytest.raises(HopExportMailboxError) as exc_info:
        latest_hop_export("25759")
    assert exc_info.value.reason == "mismatch"
    assert exc_info.value.found == "99999"


def test_latest_missing_meta_mailbox(files_root: Path) -> None:
    _touch_hop(
        files_root,
        "25759",
        _SID_A,
        1,
        body={"messages": []},
    )
    with pytest.raises(HopExportMailboxError) as exc_info:
        latest_hop_export("25759")
    assert exc_info.value.reason == "missing"


def test_latest_unreadable_json(files_root: Path) -> None:
    d = _export_dir(files_root)
    (d / f"25759-1-current_{_SID_A}.json").write_text("{bad", encoding="utf-8")
    with pytest.raises(HopExportMailboxError) as exc_info:
        latest_hop_export("25759")
    assert exc_info.value.reason == "unreadable"


def test_latest_ok_without_written_at_unix(files_root: Path) -> None:
    _touch_hop(
        files_root,
        "25759",
        _SID_A,
        1,
        body={
            "meta": {"mailbox": "25759"},
            "messages": [],
        },
    )
    row = latest_hop_export("25759")
    assert row is not None
    assert row.session == _SID_A


def test_latest_skips_opening_older_malformed(files_root: Path) -> None:
    d = _export_dir(files_root)
    (d / f"25759-1-current_{_SID_A}.json").write_text("{{", encoding="utf-8")
    _touch_hop(files_root, "25759", _SID_B, 2)
    row = latest_hop_export("25759")
    assert row is not None
    assert row.session == _SID_B


def test_uri_rel_from_writer_path(files_root: Path) -> None:
    sid = _SID_A
    path = default_hop_out_path("25759", sid, written_at=42)
    payload = {"transcript_id": sid, "meta": {"message_count": 0}, "messages": []}
    write_transcript_json(payload, mailbox="25759", written_at=42)
    rows = list_hop_exports("25759")
    assert rows[0].uri == cortex_uri_for_out_path(path)
    assert rows[0].rel == f"tmp/cursor-transcripts/{path.name}"


def test_symlink_and_subdir_skipped(files_root: Path) -> None:
    d = _export_dir(files_root)
    real = _touch_hop(files_root, "25759", _SID_A, 1)
    link_name = f"25759-2-current_{_SID_B}.json"
    os.symlink(real, d / link_name)
    (d / f"25759-3-current_{_SID_C}.json").mkdir()
    rows = list_hop_exports("25759")
    assert len(rows) == 1
    assert rows[0].session == _SID_A


def test_normalize_mailbox_value_error_shape() -> None:
    with pytest.raises(ValueError, match="^mailbox_required$"):
        normalize_mailbox_id("")