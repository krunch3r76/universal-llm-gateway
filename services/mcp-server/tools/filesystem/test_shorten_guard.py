"""fs write refuses a silent shorter overwrite (assertion 46193)."""

from __future__ import annotations

from pathlib import Path

import pytest

from tools.filesystem import _ops_text as ops_text
from tools.filesystem import _ops_write as ops_write
from tools.filesystem import _paths as paths
from tools.filesystem._files_dispatcher import dispatch_files_op
from tools.filesystem._fs_dispatch import dispatch_workspaces_op


@pytest.fixture
def sandbox_root(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    root = tmp_path / "files"
    root.mkdir()
    monkeypatch.setattr(paths, "SANDBOX_ROOT", root)
    monkeypatch.setattr(ops_write, "record", lambda *_args, **_kwargs: None)
    monkeypatch.setenv("ULG_FS_WRITE_STAGE_DIR", str(tmp_path / "stage"))
    return root


def test_shorter_overwrite_without_admission_is_rejected(sandbox_root: Path) -> None:
    rel = "notes/spec.md"
    ops_text.write_file_impl(rel, "hello-world")
    rejected = ops_text.write_file_impl(rel, "hello")
    assert rejected["reason"] == "write.shorten_refused"
    assert rejected["prior_bytes"] == len(b"hello-world")
    assert rejected["attempted_bytes"] == len(b"hello")
    assert (sandbox_root / rel).read_text(encoding="utf-8") == "hello-world"


def test_force_shorter_overwrite_acks_and_replaces(sandbox_root: Path) -> None:
    rel = "notes/spec.md"
    ops_text.write_file_impl(rel, "hello-world")
    written = ops_text.write_file_impl(rel, "hello", force=True)
    assert written["status"] == "written"
    assert written["force_ack"] is True
    assert written["truncation_ack"] == "force"
    assert (sandbox_root / rel).read_text(encoding="utf-8") == "hello"


def test_stage_then_confirm_leaves_original_until_confirm(sandbox_root: Path) -> None:
    rel = "notes/spec.md"
    dest = sandbox_root / rel
    ops_text.write_file_impl(rel, "hello-world")
    staged = ops_text.write_file_impl(rel, "hello", stage=True)
    assert staged["status"] == "staged"
    assert staged["original_intact"] is True
    assert dest.read_text(encoding="utf-8") == "hello-world"
    token = staged["confirm_token"]
    confirmed = ops_text.write_file_impl(rel, "hello", confirm=token)
    assert confirmed["status"] == "written"
    assert confirmed["confirm_ack"] is True
    assert confirmed["truncation_ack"] == "confirm"
    assert dest.read_text(encoding="utf-8") == "hello"


def test_confirm_token_mismatch_leaves_original(sandbox_root: Path) -> None:
    rel = "notes/spec.md"
    ops_text.write_file_impl(rel, "hello-world")
    ops_text.write_file_impl(rel, "hello", stage=True)
    rejected = ops_text.write_file_impl(rel, "hello", confirm="0" * 64)
    assert rejected["reason"] == "write.confirm_token_mismatch"
    assert (sandbox_root / rel).read_text(encoding="utf-8") == "hello-world"


def test_confirm_body_mismatch_leaves_original(sandbox_root: Path) -> None:
    rel = "notes/spec.md"
    ops_text.write_file_impl(rel, "hello-world")
    staged = ops_text.write_file_impl(rel, "hello", stage=True)
    rejected = ops_text.write_file_impl(rel, "hell!", confirm=staged["confirm_token"])
    assert rejected["reason"] == "write.confirm_mismatch"
    assert (sandbox_root / rel).read_text(encoding="utf-8") == "hello-world"


def test_confirm_stale_when_predecessor_changes(sandbox_root: Path) -> None:
    rel = "notes/spec.md"
    dest = sandbox_root / rel
    ops_text.write_file_impl(rel, "hello-world")
    staged = ops_text.write_file_impl(rel, "hello", stage=True)
    dest.write_text("hello-world!", encoding="utf-8")
    rejected = ops_text.write_file_impl(rel, "hello", confirm=staged["confirm_token"])
    assert rejected["reason"] == "write.confirm_stale"
    assert dest.read_text(encoding="utf-8") == "hello-world!"


def test_confirm_token_reuse_after_publish_is_refused(sandbox_root: Path) -> None:
    rel = "notes/spec.md"
    dest = sandbox_root / rel
    ops_text.write_file_impl(rel, "hello-world")
    staged = ops_text.write_file_impl(rel, "hello", stage=True)
    token = staged["confirm_token"]
    first = ops_text.write_file_impl(rel, "hello", confirm=token)
    assert first["status"] == "written"
    assert dest.read_text(encoding="utf-8") == "hello"
    reused = ops_text.write_file_impl(rel, "hello", confirm=token)
    assert reused["reason"] == "write.confirm_missing"
    assert dest.read_text(encoding="utf-8") == "hello"


def test_confirm_with_matching_expected_sha256_publishes(
    sandbox_root: Path,
) -> None:
    import hashlib

    rel = "notes/spec.md"
    dest = sandbox_root / rel
    ops_text.write_file_impl(rel, "hello-world")
    prior = hashlib.sha256(b"hello-world").hexdigest()
    staged = ops_text.write_file_impl(rel, "hello", stage=True)
    confirmed = ops_text.write_file_impl(
        rel,
        "hello",
        confirm=staged["confirm_token"],
        expected_sha256=prior,
    )
    assert confirmed["status"] == "written"
    assert confirmed["confirm_ack"] is True
    assert dest.read_text(encoding="utf-8") == "hello"


def test_create_and_same_length_replace_stay_direct(sandbox_root: Path) -> None:
    rel = "notes/spec.md"
    created = ops_text.write_file_impl(rel, "version-one")
    assert created["status"] == "written"
    replaced = ops_text.write_file_impl(rel, "version-two")
    assert replaced["status"] == "written"
    assert "force_ack" not in replaced
    assert (sandbox_root / rel).read_text(encoding="utf-8") == "version-two"
    longer = ops_text.write_file_impl(rel, "version-two-extended")
    assert longer["status"] == "written"
    assert (sandbox_root / rel).read_text(encoding="utf-8") == "version-two-extended"


def test_force_and_stage_together_are_rejected(sandbox_root: Path) -> None:
    rel = "notes/spec.md"
    ops_text.write_file_impl(rel, "hello-world")
    with pytest.raises(ValueError, match="mutually exclusive"):
        ops_text.write_file_impl(rel, "hello", force=True, stage=True)
    assert (sandbox_root / rel).read_text(encoding="utf-8") == "hello-world"


def test_files_dispatch_refuses_shorter_write(sandbox_root: Path) -> None:
    rel = "notes/spec.md"
    dispatch_files_op("write", rel, content="hello-world")
    rejected = dispatch_files_op("write", rel, content="hello")
    assert rejected["reason"] == "write.shorten_refused"
    assert (sandbox_root / rel).read_text(encoding="utf-8") == "hello-world"


def test_write_project_file_refuses_shorter_until_force(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tools import project

    monkeypatch.setattr(project, "_PROJECT_ROOT", tmp_path)
    monkeypatch.setattr(project, "record", lambda *_args, **_kwargs: None)
    monkeypatch.setenv("ULG_FS_WRITE_STAGE_DIR", str(tmp_path / "stage"))
    target = tmp_path / "note.md"
    target.write_text("hello-world", encoding="utf-8")
    captured: dict = {}

    class Capture:
        def tool(self, **_kwargs):
            def deco(fn):
                captured[fn.__name__] = fn
                return fn

            return deco

    project.register_project_tools(Capture())
    rejected = captured["write_project_file"]("note.md", "hello")
    assert rejected["reason"] == "write.shorten_refused"
    assert target.read_text(encoding="utf-8") == "hello-world"
    staged = captured["write_project_file"]("note.md", "hello", stage=True)
    assert staged["status"] == "staged"
    assert target.read_text(encoding="utf-8") == "hello-world"
    confirmed = captured["write_project_file"](
        "note.md", "hello", confirm=staged["confirm_token"]
    )
    assert confirmed["status"] == "written"
    assert confirmed["confirm_ack"] is True
    assert target.read_text(encoding="utf-8") == "hello"


def test_workspaces_write_forwards_admission_flags() -> None:
    seen: dict[str, object] = {}

    def fn(
        path: str,
        content: str,
        force: bool = False,
        stage: bool = False,
        confirm: str = "",
    ) -> dict[str, str]:
        seen["path"] = path
        seen["content"] = content
        seen["force"] = force
        seen["stage"] = stage
        seen["confirm"] = confirm
        return {"status": "written"}

    result = dispatch_workspaces_op(
        "write",
        "notes/a.md",
        None,
        "hello",
        "",
        0,
        False,
        False,
        False,
        3,
        0,
        0,
        {"write_project_file": fn},
        {},
        force=True,
    )
    assert result["status"] == "written"
    assert seen == {
        "path": "notes/a.md",
        "content": "hello",
        "force": True,
        "stage": False,
        "confirm": "",
    }
