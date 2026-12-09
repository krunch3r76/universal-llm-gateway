"""Durable write + verify-after-write regression tests."""

from __future__ import annotations

import base64
import os
from pathlib import Path
from unittest.mock import patch

import pytest

from tools import _durable_write as durable_mod
from tools._durable_write import (
    WriteVerifyError,
    content_sha256_hex,
    durable_write_text,
    lookup_write_by_idempotency_key,
    run_idempotent_write,
    verify_persisted,
)
from tools._hashing import sha256_hex_of_file
from tools.file_editor import perform_edit
from tools.filesystem import _ops_binary as ops_binary
from tools.filesystem import _ops_paths as ops_paths
from tools.filesystem import _ops_search as ops_search
from tools.filesystem import _ops_text as ops_text
from tools.filesystem import _ops_write as ops_write
from tools.filesystem import _paths as paths


@pytest.fixture
def sandbox_root(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    root = tmp_path / "files"
    root.mkdir()
    monkeypatch.setattr(paths, "SANDBOX_ROOT", root)
    return root


def test_durable_write_text_fsyncs_file_and_parent_dir(tmp_path: Path) -> None:
    dest = tmp_path / "nested" / "note.md"
    fsync_calls: list[int] = []
    real_fsync = os.fsync

    def _track_fsync(fd: int) -> None:
        fsync_calls.append(fd)
        real_fsync(fd)

    with patch("durable_io.atomic.os.fsync", side_effect=_track_fsync):
        written_sha256 = durable_write_text(dest, "hello durable")

    assert dest.read_text(encoding="utf-8") == "hello durable"
    assert written_sha256 == sha256_hex_of_file(dest)
    assert len(fsync_calls) >= 2


def test_verify_persisted_raises_on_mismatch(tmp_path: Path) -> None:
    dest = tmp_path / "note.md"
    dest.write_text("actual", encoding="utf-8")
    with pytest.raises(WriteVerifyError) as exc_info:
        verify_persisted(dest, "0" * 64)
    assert exc_info.value.reason == "write_verify_failed"
    assert exc_info.value.expected_sha256 == "0" * 64


def test_write_file_impl_errors_on_stale_post_write_read(
    sandbox_root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(ops_write, "record", lambda *_args, **_kwargs: None)
    rel = "notes/spec.md"
    stale_sha = "deadbeef" * 8

    def _stale_verify(dest: Path, expected_sha256: str) -> None:
        raise WriteVerifyError(
            dest,
            expected_sha256=expected_sha256,
            actual_sha256=stale_sha,
        )

    monkeypatch.setattr(ops_write, "verify_persisted", _stale_verify)

    result = ops_text.write_file_impl(rel, "version-one")
    assert result["reason"] == "write_verify_failed"
    assert result["actual_sha256"] == stale_sha
    assert "status" not in result


def test_edit_file_impl_errors_on_stale_post_write_read(
    sandbox_root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(ops_text, "record", lambda *_args, **_kwargs: None)
    rel = "notes/spec.md"
    (sandbox_root / rel).parent.mkdir(parents=True, exist_ok=True)
    (sandbox_root / rel).write_text("old-target\n", encoding="utf-8")
    stale_sha = "cafebabe" * 8

    def _stale_verify(dest: Path, expected_sha256: str) -> None:
        raise WriteVerifyError(
            dest,
            expected_sha256=expected_sha256,
            actual_sha256=stale_sha,
        )

    monkeypatch.setattr("tools.file_editor.verify_persisted", _stale_verify)

    result = ops_text.edit_file_impl(
        rel,
        "replace",
        "new-content\n",
        target="old-target",
    )
    assert result["reason"] == "write_verify_failed"
    assert result["actual_sha256"] == stale_sha
    assert "status" not in result


def test_perform_edit_raises_on_stale_post_write_read(tmp_path: Path) -> None:
    target = tmp_path / "note.md"
    target.write_text("old-target\n", encoding="utf-8")
    stale_sha = "feedface" * 8

    def _stale_verify(dest: Path, expected_sha256: str) -> None:
        raise WriteVerifyError(
            dest,
            expected_sha256=expected_sha256,
            actual_sha256=stale_sha,
        )

    with patch("tools.file_editor.verify_persisted", side_effect=_stale_verify):
        with pytest.raises(WriteVerifyError) as exc_info:
            perform_edit(
                target,
                "replace",
                "new-content\n",
                target_str="old-target",
            )
    assert exc_info.value.actual_sha256 == stale_sha


def test_write_binary_impl_errors_on_stale_post_write_read(
    sandbox_root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(ops_binary, "record", lambda *_args, **_kwargs: None)
    stale_sha = "baadf00d" * 8

    def _stale_verify(dest: Path, expected_sha256: str) -> None:
        raise WriteVerifyError(
            dest,
            expected_sha256=expected_sha256,
            actual_sha256=stale_sha,
        )

    monkeypatch.setattr(ops_binary, "verify_persisted", _stale_verify)

    import base64

    result = ops_binary.write_binary_impl(
        "bin/data.bin",
        base64.b64encode(b"payload").decode("ascii"),
    )
    assert result["reason"] == "write_verify_failed"
    assert result["actual_sha256"] == stale_sha


def test_durable_helper_invoked_for_cortex_write(
    sandbox_root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(ops_write, "record", lambda *_args, **_kwargs: None)
    calls: list[tuple[Path, str]] = []
    real = durable_mod.durable_write_text

    def _track(dest: Path, content: str, **kwargs: object) -> str:
        calls.append((dest, content))
        return real(dest, content, **kwargs)

    monkeypatch.setattr(ops_write, "durable_write_text", _track)
    ops_text.write_file_impl("notes/new.md", "hello")
    assert calls and calls[0][1] == "hello"


_RECON_THEME_PATH = "notes/system/recon/my-label/{theme}.md"
_CLEAN_RECON_PATH = "notes/system/recon/my-label/actual-theme.md"


def test_write_rejects_unsubstituted_template_token(
    sandbox_root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(ops_write, "record", lambda *_args, **_kwargs: None)
    with pytest.raises(ValueError, match=r"\{theme\}") as exc_info:
        ops_text.write_file_impl(_RECON_THEME_PATH, "body")
    assert _RECON_THEME_PATH in str(exc_info.value)


def test_write_succeeds_on_fully_rendered_path(
    sandbox_root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(ops_write, "record", lambda *_args, **_kwargs: None)
    result = ops_text.write_file_impl(_CLEAN_RECON_PATH, "rendered body")
    assert result["status"] == "written"
    assert (sandbox_root / _CLEAN_RECON_PATH).read_text(
        encoding="utf-8"
    ) == "rendered body"


def test_read_list_search_unaffected_by_template_tokens(
    sandbox_root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tools._file_helpers import read_file_result as _read_file_result

    monkeypatch.setattr(
        ops_text,
        "read_file_result",
        lambda path, **kwargs: _read_file_result(path, root=sandbox_root, **kwargs),
    )
    monkeypatch.setattr(ops_text, "SANDBOX_ROOT", sandbox_root)
    monkeypatch.setattr(ops_text, "record", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(ops_search, "record", lambda *_args, **_kwargs: None)
    rel = _RECON_THEME_PATH
    target = sandbox_root / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("existing sidecar\n", encoding="utf-8")

    read_result = ops_text.read_file_impl(rel)
    assert read_result["content"] == "existing sidecar\n"

    list_result = ops_text.list_files_impl("notes/system/recon/my-label")
    assert rel in list_result["files"]

    search_result = ops_search.search_path_impl(rel, "sidecar")
    assert search_result["matches"]


@pytest.mark.parametrize(
    ("impl", "args"),
    [
        (ops_text.edit_file_impl, ("notes/{theme}.md", "append", "tail\n")),
        (
            ops_binary.write_binary_impl,
            ("notes/{theme}.md", base64.b64encode(b"x").decode("ascii")),
        ),
        (
            ops_binary.append_binary_impl,
            ("notes/{theme}.md", base64.b64encode(b"x").decode("ascii")),
        ),
    ],
)
def test_write_ops_reject_template_tokens(
    sandbox_root: Path,
    monkeypatch: pytest.MonkeyPatch,
    impl: object,
    args: tuple,
) -> None:
    monkeypatch.setattr(ops_text, "record", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(ops_binary, "record", lambda *_args, **_kwargs: None)
    rel = args[0]
    if impl is ops_text.edit_file_impl:
        target = sandbox_root / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("head\n", encoding="utf-8")
    with pytest.raises(ValueError, match=r"\{theme\}"):
        impl(*args)


def test_edit_prepend_replace_insert_reject_template_tokens(
    sandbox_root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(ops_text, "record", lambda *_args, **_kwargs: None)
    rel = "notes/{theme}.md"
    target = sandbox_root / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("needle\n", encoding="utf-8")

    for op, kwargs in (
        ("prepend", {}),
        ("replace", {"target": "needle"}),
        ("insert_at_line", {"line": 1}),
    ):
        with pytest.raises(ValueError, match=r"\{theme\}"):
            ops_text.edit_file_impl(rel, op, "x\n", **kwargs)


def test_move_copy_reject_template_target_only(
    sandbox_root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(ops_paths, "record", lambda *_args, **_kwargs: None)
    src_rel = _CLEAN_RECON_PATH
    src = sandbox_root / src_rel
    src.parent.mkdir(parents=True, exist_ok=True)
    src.write_text("payload\n", encoding="utf-8")

    with pytest.raises(ValueError, match=r"\{theme\}"):
        ops_paths.move_file_impl(src_rel, _RECON_THEME_PATH)
    with pytest.raises(ValueError, match=r"\{theme\}"):
        ops_paths.copy_file_impl(src_rel, _RECON_THEME_PATH)

    dst_rel = "notes/system/recon/my-label/moved-theme.md"
    move_result = ops_paths.move_file_impl(src_rel, dst_rel)
    assert move_result["status"] == "moved"
    assert (sandbox_root / dst_rel).read_text(encoding="utf-8") == "payload\n"


def test_keyed_binary_write_replay_single_file(
    sandbox_root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(ops_binary, "record", lambda *_args, **_kwargs: None)
    import base64

    key = "binary-idem-key-abcdef12"
    payload = base64.b64encode(b"idem-payload").decode("ascii")
    rel = "bin/idem.dat"
    first = ops_binary.write_binary_impl(rel, payload, idempotency_key=key)
    second = ops_binary.write_binary_impl(rel, payload, idempotency_key=key)
    assert first.get("status") == "written"
    assert second.get("idempotent_replay") is True
    assert first["written_sha256"] == second["written_sha256"]
    assert lookup_write_by_idempotency_key(key) is not None


def test_read_idempotency_key_landed_with_digest(
    sandbox_root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(ops_binary, "record", lambda *_args, **_kwargs: None)
    import base64

    key = "lookup-landed-key-abcdef12"
    raw = b"classify-me"
    rel = "bin/classify.bin"
    posted = ops_binary.write_binary_impl(
        rel,
        base64.b64encode(raw).decode("ascii"),
        idempotency_key=key,
    )
    _ = posted
    landed = lookup_write_by_idempotency_key(key)
    assert landed is not None
    assert landed["written_sha256"] == content_sha256_hex(raw)
    assert landed["path"] == rel.lstrip("/")


def test_read_idempotency_key_not_landed(
    sandbox_root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(ops_binary, "record", lambda *_args, **_kwargs: None)
    assert lookup_write_by_idempotency_key("never-written-key-abcdef1") is None


def test_keyed_write_different_body_replays_first_digest(
    sandbox_root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(ops_binary, "record", lambda *_args, **_kwargs: None)
    import base64

    key = "diff-body-binary-key-ab12"
    rel = "bin/diff.bin"
    first = ops_binary.write_binary_impl(
        rel,
        base64.b64encode(b"first").decode("ascii"),
        idempotency_key=key,
    )
    second = ops_binary.write_binary_impl(
        rel,
        base64.b64encode(b"other").decode("ascii"),
        idempotency_key=key,
    )
    assert second.get("idempotent_replay") is True
    assert second["written_sha256"] == first["written_sha256"]
    landed = lookup_write_by_idempotency_key(key)
    assert landed is not None
    assert landed["written_sha256"] == content_sha256_hex(b"first")


def test_keyed_binary_write_concurrent_single_file(
    sandbox_root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import base64
    import threading

    monkeypatch.setattr(ops_binary, "record", lambda *_args, **_kwargs: None)
    key = "concurrent-binary-key-ab12"
    rel = "bin/parallel.bin"
    payload = base64.b64encode(b"parallel").decode("ascii")
    digests: list[str] = []

    def once() -> None:
        out = ops_binary.write_binary_impl(rel, payload, idempotency_key=key)
        digests.append(str(out.get("written_sha256")))

    t1 = threading.Thread(target=once)
    t2 = threading.Thread(target=once)
    t1.start()
    t2.start()
    t1.join(timeout=15)
    t2.join(timeout=15)
    assert len(set(digests)) == 1


def _child_run_idempotent_write_then_exit(
    sandbox_root: str,
    sandbox: str,
    rel_path: str,
    key: str,
    body: bytes,
) -> None:
    """Child helper: persist file then exit before finalize (simulates kill)."""
    import os

    from tools.filesystem import _paths as paths

    paths.SANDBOX_ROOT = Path(sandbox_root)
    dest = paths.SANDBOX_ROOT / rel_path.lstrip("/")
    dest.parent.mkdir(parents=True, exist_ok=True)
    digest = content_sha256_hex(body)

    def perform() -> dict[str, object]:
        durable_write_text(dest, body.decode("utf-8"))
        os._exit(0)

    run_idempotent_write(
        idempotency_key=key,
        sandbox=sandbox,
        rel_path=rel_path,
        content_sha256=digest,
        perform=perform,
    )


def test_crash_after_persist_classifies_by_key_not_404(
    sandbox_root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """F1: pending row + on-disk effect must classify as landed, not 404."""
    import multiprocessing as mp

    key = "crash-after-persist-key-ab12"
    rel = "notes/crash-landed.md"
    body = b"# note\n\ncrashed-landed\n"
    digest = content_sha256_hex(body)
    proc = mp.get_context("spawn").Process(
        target=_child_run_idempotent_write_then_exit,
        args=(str(sandbox_root), "cortex", rel, key, body),
    )
    proc.start()
    proc.join(timeout=15)
    assert proc.exitcode == 0
    assert (sandbox_root / rel).read_text(encoding="utf-8") == body.decode("utf-8")
    landed = lookup_write_by_idempotency_key(key)
    assert landed is not None, "must not treat landed file as not-landed (404)"
    assert landed["written_sha256"] == digest


def test_same_key_retry_after_crash_never_raises_integrity_error(
    sandbox_root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """F2: stale __pending__ row must reconcile on retry, not wedge the key."""
    import multiprocessing as mp

    monkeypatch.setattr(ops_binary, "record", lambda *_args, **_kwargs: None)
    key = "crash-retry-key-abcdef12"
    rel = "notes/crash-retry.md"
    body = b"retry-body\n"
    crash = mp.get_context("spawn").Process(
        target=_child_run_idempotent_write_then_exit,
        args=(str(sandbox_root), "cortex", rel, key, body),
    )
    crash.start()
    crash.join(timeout=15)
    assert crash.exitcode == 0

    import base64

    second = ops_binary.write_binary_impl(
        rel,
        base64.b64encode(body).decode("ascii"),
        idempotency_key=key,
    )
    assert second.get("idempotent_replay") is True
    assert lookup_write_by_idempotency_key(key) is not None


def test_incidental_braces_with_whitespace_not_rejected(
    sandbox_root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(ops_text, "record", lambda *_args, **_kwargs: None)
    rel = "notes/system/recon/{ not a token }/note.md"
    result = ops_text.write_file_impl(rel, "allowed")
    assert result["status"] == "written"
