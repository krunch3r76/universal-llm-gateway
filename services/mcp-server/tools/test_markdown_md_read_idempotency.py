"""md_read classify-by-key and keyed md_append replay (inc7 part 2 fix round)."""

from __future__ import annotations

import asyncio
import multiprocessing as mp
import time
from pathlib import Path

import pytest
from fastmcp import FastMCP

from tools._durable_write import (
    content_sha256_hex,
    durable_write_text,
    run_idempotent_write,
)
from tools.filesystem import _paths as fs_paths
from tools.markdown_tool import register_markdown_tools

pytestmark = pytest.mark.offline

_SEED = "# Doc\n\n## Body\n\nseed\n"
_REL = "notes/inc7/md-idem-classify.md"
_KEY_LANDED = "md-append-idem-key-abcdef12"
_KEY_MISSING = "never-written-md-key-abcdef1"


@pytest.fixture
def md_tool(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    root = tmp_path / "files"
    root.mkdir()
    monkeypatch.setattr(fs_paths, "SANDBOX_ROOT", root)
    monkeypatch.setattr("tools.markdown_tool._FILES_ROOT", root)
    monkeypatch.setattr("tools.markdown_tool.record", lambda *_a, **_k: None)
    target = root / _REL
    target.parent.mkdir(parents=True)
    target.write_text(_SEED, encoding="utf-8")
    mcp = FastMCP("md-read-idempotency")
    register_markdown_tools(mcp)
    tools = asyncio.run(mcp.list_tools())
    return next(t for t in tools if t.name == "markdown").fn


def test_md_read_idempotency_key_landed_after_keyed_append(md_tool) -> None:
    first = md_tool(
        op="append_section",
        path=_REL,
        sandbox="cortex",
        section="Body",
        content="\nidem-line\n",
        idempotency_key=_KEY_LANDED,
    )
    assert first.get("status") == "appended"
    written = first["written_sha256"]
    _ = first  # lost response
    classified = md_tool(
        op="read_section",
        path="",
        sandbox="cortex",
        idempotency_key=_KEY_LANDED,
    )
    assert "error" not in classified
    assert classified["path"] == _REL.lstrip("/")
    assert classified["written_sha256"] == written
    assert classified["data"]["written_sha256"] == written


def test_md_read_idempotency_key_not_landed(md_tool) -> None:
    out = md_tool(
        op="read_section",
        path="",
        sandbox="cortex",
        idempotency_key=_KEY_MISSING,
    )
    assert out.get("status_code") == 404
    assert "No write is recorded for idempotency_key" in str(out.get("error"))
    assert _KEY_MISSING in str(out.get("error"))


def test_md_read_without_key_requires_path(md_tool) -> None:
    missing = md_tool(op="read_section", path="", sandbox="cortex")
    assert missing == {"error": "'path' is required"}
    manifest = md_tool(op="read_section", path=_REL, sandbox="cortex")
    assert manifest.get("selection") == "manifest"
    assert "sections" in manifest


def test_md_read_idempotency_key_conflict_with_path(md_tool) -> None:
    out = md_tool(
        op="read_section",
        path=_REL,
        sandbox="cortex",
        idempotency_key=_KEY_LANDED,
    )
    assert out.get("reason") == "get_turn_selector_conflict"


def test_md_append_idempotency_replay_appends_once(md_tool) -> None:
    key = "md-append-replay-key-abcdef12"
    first = md_tool(
        op="append_section",
        path=_REL,
        sandbox="cortex",
        section="Body",
        content="\nfirst-append\n",
        idempotency_key=key,
    )
    second = md_tool(
        op="append_section",
        path=_REL,
        sandbox="cortex",
        section="Body",
        content="\nsecond-should-not-land\n",
        idempotency_key=key,
    )
    assert first.get("status") == "appended"
    assert second.get("idempotent_replay") is True
    assert second["written_sha256"] == first["written_sha256"]
    body_file = (fs_paths.SANDBOX_ROOT / _REL).read_text(encoding="utf-8")
    assert "first-append" in body_file
    assert "second-should-not-land" not in body_file


def _md_concurrent_process_worker(root_path: str, rel: str, key: str) -> None:
    import asyncio

    from fastmcp import FastMCP

    from tools import markdown_tool as mt
    from tools.filesystem import _paths as paths
    from tools.markdown_tool import register_markdown_tools

    paths.SANDBOX_ROOT = Path(root_path)
    mt._FILES_ROOT = Path(root_path)
    mt.record = lambda *_a, **_k: None  # type: ignore[method-assign]
    mcp = FastMCP("md-proc-worker")
    register_markdown_tools(mcp)
    tools = asyncio.run(mcp.list_tools())
    fn = next(t for t in tools if t.name == "markdown").fn
    fn(
        op="append_section",
        path=rel,
        sandbox="cortex",
        section="Body",
        content="\nconc-p\n",
        idempotency_key=key,
    )


def _crash_child_markdown_claim(
    sandbox_root: str, rel: str, key: str, seed: str
) -> None:
    import os

    from tools.filesystem import _paths as paths

    root = Path(sandbox_root)
    paths.SANDBOX_ROOT = root
    target = root / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(seed, encoding="utf-8")
    preview = seed + "\npost-crash\n"
    digest = content_sha256_hex(preview)

    def perform() -> dict[str, object]:
        durable_write_text(target, preview)
        os._exit(0)

    run_idempotent_write(
        idempotency_key=key,
        sandbox="cortex",
        rel_path=rel,
        content_sha256=digest,
        perform=perform,
    )


def test_md_read_classifies_after_crash_before_finalize(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """F1 on markdown path: md_read by key after simulated crash before finalize."""
    root = tmp_path / "files"
    root.mkdir()
    monkeypatch.setattr(fs_paths, "SANDBOX_ROOT", root)
    key = "md-crash-classify-key-ab12"
    proc = mp.get_context("spawn").Process(
        target=_crash_child_markdown_claim,
        args=(str(root), _REL, key, _SEED),
    )
    proc.start()
    proc.join(timeout=15)
    assert proc.exitcode == 0
    monkeypatch.setattr("tools.markdown_tool._FILES_ROOT", root)
    monkeypatch.setattr("tools.markdown_tool.record", lambda *_a, **_k: None)
    mcp = FastMCP("md-crash-read")
    register_markdown_tools(mcp)
    tools = asyncio.run(mcp.list_tools())
    md_tool = next(t for t in tools if t.name == "markdown").fn
    classified = md_tool(
        op="read_section",
        path="",
        sandbox="cortex",
        idempotency_key=key,
    )
    assert "error" not in classified
    assert classified["path"] == _REL.lstrip("/")


def test_post_persist_record_raise_retry_single_copy(md_tool, monkeypatch) -> None:
    """F3: exception after persist must finalize from file; retry must not duplicate."""
    from tools import markdown_tool as mt

    calls = {"n": 0}

    def _boom(*_a, **_k) -> None:
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("post-persist signal")

    monkeypatch.setattr(mt, "record", _boom)
    key = "post-persist-raise-key-ab12"
    with pytest.raises(RuntimeError):
        md_tool(
            op="append_section",
            path=_REL,
            sandbox="cortex",
            section="Body",
            content="\nonce-only\n",
            idempotency_key=key,
        )
    classified = md_tool(
        op="read_section",
        path="",
        sandbox="cortex",
        idempotency_key=key,
    )
    assert "error" not in classified
    second = md_tool(
        op="append_section",
        path=_REL,
        sandbox="cortex",
        section="Body",
        content="\nshould-not-duplicate\n",
        idempotency_key=key,
    )
    assert second.get("idempotent_replay") is True
    body = (fs_paths.SANDBOX_ROOT / _REL).read_text(encoding="utf-8")
    assert body.count("once-only") == 1
    assert "should-not-duplicate" not in body


def test_replace_section_missing_target_returns_error_dict(md_tool) -> None:
    """F4: keyless replace_section must return error dict, not raise."""
    out = md_tool(
        op="replace_section",
        path=_REL,
        sandbox="cortex",
        section="Body",
        target="no-such-needle",
        content="x",
    )
    assert "error" in out
    assert out.get("status") != "replaced"


def test_delete_section_missing_returns_error_dict(md_tool) -> None:
    """F4: keyless delete_section must return error dict, not raise."""
    out = md_tool(
        op="delete_section",
        path=_REL,
        sandbox="cortex",
        section="NoSuchSection",
    )
    assert "error" in out
    assert out.get("status") != "deleted"


def test_md_append_concurrent_threads_single_copy(md_tool) -> None:
    """Passing observation (c) threads: one copy under concurrent same-key append."""
    import threading

    key = "md-concurrent-thread-key-ab"
    errors: list[BaseException] = []
    digests: list[str] = []

    def once() -> None:
        try:
            out = md_tool(
                op="append_section",
                path=_REL,
                sandbox="cortex",
                section="Body",
                content="\nconc-t\n",
                idempotency_key=key,
            )
            digests.append(str(out.get("written_sha256")))
        except BaseException as exc:  # pragma: no cover - assertion below
            errors.append(exc)

    t1 = threading.Thread(target=once)
    t2 = threading.Thread(target=once)
    t1.start()
    t2.start()
    t1.join(timeout=15)
    t2.join(timeout=15)
    assert not errors
    assert len(set(digests)) == 1


def test_md_append_concurrent_processes_single_copy(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Passing observation (c) processes: one copy under concurrent same-key append."""
    root = tmp_path / "files"
    root.mkdir()
    monkeypatch.setattr(fs_paths, "SANDBOX_ROOT", root)
    target = root / _REL
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(_SEED, encoding="utf-8")

    key = "md-concurrent-proc-key-ab"
    root_s = str(root)
    p1 = mp.get_context("spawn").Process(
        target=_md_concurrent_process_worker, args=(root_s, _REL, key)
    )
    p2 = mp.get_context("spawn").Process(
        target=_md_concurrent_process_worker, args=(root_s, _REL, key)
    )
    p1.start()
    p2.start()
    p1.join(timeout=30)
    p2.join(timeout=30)
    body = target.read_text(encoding="utf-8")
    assert body.count("conc-p") == 1


def test_md_append_different_body_replays_first(md_tool) -> None:
    """Passing observation (d): different-body retry replays first receipt."""
    key = "md-diff-body-replay-key-ab"
    first = md_tool(
        op="append_section",
        path=_REL,
        sandbox="cortex",
        section="Body",
        content="\nfirst-body\n",
        idempotency_key=key,
    )
    second = md_tool(
        op="append_section",
        path=_REL,
        sandbox="cortex",
        section="Body",
        content="\nother-body\n",
        idempotency_key=key,
    )
    assert second.get("idempotent_replay") is True
    assert second["written_sha256"] == first["written_sha256"]
    body = (fs_paths.SANDBOX_ROOT / _REL).read_text(encoding="utf-8")
    assert "first-body" in body
    assert "other-body" not in body


def _markdown_fn(root: Path):
    from tools import markdown_tool as mt

    fs_paths.SANDBOX_ROOT = root
    mt._FILES_ROOT = root
    mcp = FastMCP("md-idem-child")
    register_markdown_tools(mcp)
    tools = asyncio.run(mcp.list_tools())
    return next(t for t in tools if t.name == "markdown").fn


def _seed_markdown(root: Path, rel: str, seed: str) -> None:
    target = root / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    if not target.exists():
        target.write_text(seed, encoding="utf-8")


def _child_keyed_append_exit_before_finalize(
    root_path: str, rel: str, key: str, content: str, seed: str
) -> None:
    import os

    from tools import markdown_tool as mt

    root = Path(root_path)
    fs_paths.SANDBOX_ROOT = root
    mt._FILES_ROOT = root
    _seed_markdown(root, rel, seed)
    fn = _markdown_fn(root)
    mt.record = lambda *_a, **_k: os._exit(0)  # type: ignore[method-assign]
    fn(
        op="append_section",
        path=rel,
        sandbox="cortex",
        section="Body",
        content=content,
        idempotency_key=key,
    )


def _child_keyed_append_keyless_gap_then_exit(
    root_path: str, rel: str, key: str, content: str, seed: str
) -> None:
    """Keyless bytes land after preview and before the locked read-modify-write."""
    import os

    from durable_io.atomic import durable_rmw_text as atomic_rmw

    from tools import markdown_tool as mt

    root = Path(root_path)
    fs_paths.SANDBOX_ROOT = root
    mt._FILES_ROOT = root
    _seed_markdown(root, rel, seed)
    real = mt.durable_rmw_text

    def _gap(dest: Path, transform, **kwargs):  # type: ignore[no-untyped-def]
        atomic_rmw(dest, lambda text: text + "\nkeyless-gap\n")
        return real(dest, transform, **kwargs)

    mt.durable_rmw_text = _gap  # type: ignore[method-assign]
    fn = _markdown_fn(root)
    mt.record = lambda *_a, **_k: os._exit(0)  # type: ignore[method-assign]
    mt.durable_rmw_text = _gap  # type: ignore[method-assign]
    fn(
        op="append_section",
        path=rel,
        sandbox="cortex",
        section="Body",
        content=content,
        idempotency_key=key,
    )


def _child_slow_keyed_append(
    root_path: str,
    rel: str,
    key: str,
    content: str,
    seed: str,
    delay_s: float,
) -> None:
    from tools import markdown_tool as mt

    root = Path(root_path)
    fs_paths.SANDBOX_ROOT = root
    mt._FILES_ROOT = root
    _seed_markdown(root, rel, seed)
    real = mt.durable_rmw_text

    def _delayed(dest: Path, transform, **kwargs):  # type: ignore[no-untyped-def]
        time.sleep(delay_s)
        return real(dest, transform, **kwargs)

    mt.durable_rmw_text = _delayed  # type: ignore[method-assign]
    fn = _markdown_fn(root)
    mt.record = lambda *_a, **_k: None  # type: ignore[method-assign]
    mt.durable_rmw_text = _delayed  # type: ignore[method-assign]
    fn(
        op="append_section",
        path=rel,
        sandbox="cortex",
        section="Body",
        content=content,
        idempotency_key=key,
    )


def _wait_for_pending_claim(key: str, *, timeout_s: float) -> bool:
    from tools._durable_write import WRITE_IDEM_PLACEHOLDER_SHA, _idem_connect

    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        with _idem_connect() as conn:
            row = conn.execute(
                "SELECT written_sha256 FROM write_idempotency_keys "
                "WHERE idempotency_key = ? LIMIT 1",
                (key,),
            ).fetchone()
        if row is not None and str(row["written_sha256"]) == WRITE_IDEM_PLACEHOLDER_SHA:
            return True
        time.sleep(0.05)
    return False


def _start_crash_child(target, args: tuple) -> mp.Process:
    proc = mp.get_context("spawn").Process(target=target, args=args)
    proc.start()
    return proc


def test_h1_keyless_after_crashed_keyed_append_stays_one_copy(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Landed keyed append, then a keyless append, must still classify and replay."""
    root = tmp_path / "files"
    root.mkdir()
    monkeypatch.setattr(fs_paths, "SANDBOX_ROOT", root)
    monkeypatch.setattr("tools.markdown_tool._FILES_ROOT", root)
    monkeypatch.setattr("tools.markdown_tool.record", lambda *_a, **_k: None)
    rel = "notes/inc7/h1-keyless-after.md"
    key = "h1-keyless-after-crash-key"
    marker = "\nh1-keyed-body\n"
    proc = _start_crash_child(
        _child_keyed_append_exit_before_finalize,
        (str(root), rel, key, marker, _SEED),
    )
    proc.join(timeout=20)
    assert proc.exitcode == 0
    fn = _markdown_fn(root)
    keyless = fn(
        op="append_section",
        path=rel,
        sandbox="cortex",
        section="Body",
        content="\nh1-keyless-body\n",
    )
    assert keyless.get("status") == "appended"
    classified = fn(op="read_section", path="", sandbox="cortex", idempotency_key=key)
    assert "error" not in classified
    assert classified["path"] == rel
    retry = fn(
        op="append_section",
        path=rel,
        sandbox="cortex",
        section="Body",
        content="\nh1-should-not-duplicate\n",
        idempotency_key=key,
    )
    assert retry.get("idempotent_replay") is True
    assert retry["written_sha256"] == classified["written_sha256"]
    body = (root / rel).read_text(encoding="utf-8")
    assert body.count("h1-keyed-body") == 1
    assert body.count("h1-keyless-body") == 1
    assert "h1-should-not-duplicate" not in body


def test_h2_two_crashed_keys_on_one_file_each_replay_once(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Two keyed appends that both die before finalize stay classifiable."""
    root = tmp_path / "files"
    root.mkdir()
    monkeypatch.setattr(fs_paths, "SANDBOX_ROOT", root)
    monkeypatch.setattr("tools.markdown_tool._FILES_ROOT", root)
    monkeypatch.setattr("tools.markdown_tool.record", lambda *_a, **_k: None)
    rel = "notes/inc7/h2-two-keys.md"
    key_a = "h2-crashed-key-alpha-ab"
    key_b = "h2-crashed-key-beta-ab"
    for key, marker in ((key_a, "\nh2-body-a\n"), (key_b, "\nh2-body-b\n")):
        proc = _start_crash_child(
            _child_keyed_append_exit_before_finalize,
            (str(root), rel, key, marker, _SEED),
        )
        proc.join(timeout=20)
        assert proc.exitcode == 0
    fn = _markdown_fn(root)
    for key, marker, extra in (
        (key_a, "h2-body-a", "\nh2-dup-a\n"),
        (key_b, "h2-body-b", "\nh2-dup-b\n"),
    ):
        classified = fn(
            op="read_section", path="", sandbox="cortex", idempotency_key=key
        )
        assert "error" not in classified, classified
        retry = fn(
            op="append_section",
            path=rel,
            sandbox="cortex",
            section="Body",
            content=extra,
            idempotency_key=key,
        )
        assert retry.get("idempotent_replay") is True
        assert retry["written_sha256"] == classified["written_sha256"]
    body = (root / rel).read_text(encoding="utf-8")
    assert body.count("h2-body-a") == 1
    assert body.count("h2-body-b") == 1
    assert "h2-dup-a" not in body
    assert "h2-dup-b" not in body


def test_h3_keyless_between_preview_and_lock_classifies(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A keyless write in the preview-to-lock gap must not orphan the keyed claim."""
    root = tmp_path / "files"
    root.mkdir()
    monkeypatch.setattr(fs_paths, "SANDBOX_ROOT", root)
    monkeypatch.setattr("tools.markdown_tool._FILES_ROOT", root)
    monkeypatch.setattr("tools.markdown_tool.record", lambda *_a, **_k: None)
    rel = "notes/inc7/h3-preview-gap.md"
    key = "h3-preview-gap-key-ab12"
    proc = _start_crash_child(
        _child_keyed_append_keyless_gap_then_exit,
        (str(root), rel, key, "\nh3-keyed-body\n", _SEED),
    )
    proc.join(timeout=20)
    assert proc.exitcode == 0
    fn = _markdown_fn(root)
    classified = fn(op="read_section", path="", sandbox="cortex", idempotency_key=key)
    assert "error" not in classified, classified
    assert classified["written_sha256"] == content_sha256_hex((root / rel).read_bytes())
    retry = fn(
        op="append_section",
        path=rel,
        sandbox="cortex",
        section="Body",
        content="\nh3-should-not-duplicate\n",
        idempotency_key=key,
    )
    assert retry.get("idempotent_replay") is True
    body = (root / rel).read_text(encoding="utf-8")
    assert body.count("h3-keyed-body") == 1
    assert body.count("keyless-gap") == 1
    assert "h3-should-not-duplicate" not in body


@pytest.mark.parametrize("delay_s", [12.0, 30.0])
def test_i1_live_writer_claim_is_not_taken_over(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, delay_s: float
) -> None:
    """A same-key caller must not write while the claim owner is still alive."""
    root = tmp_path / "files"
    root.mkdir()
    monkeypatch.setattr(fs_paths, "SANDBOX_ROOT", root)
    monkeypatch.setattr("tools.markdown_tool._FILES_ROOT", root)
    monkeypatch.setattr("tools.markdown_tool.record", lambda *_a, **_k: None)
    rel = "notes/inc7/i1-live-claim.md"
    key = f"i1-live-claim-key-{int(delay_s)}"
    proc = _start_crash_child(
        _child_slow_keyed_append,
        (str(root), rel, key, "\ni1-slow-body\n", _SEED, delay_s),
    )
    assert _wait_for_pending_claim(key, timeout_s=20.0)
    fn = _markdown_fn(root)
    try:
        raced = fn(
            op="append_section",
            path=rel,
            sandbox="cortex",
            section="Body",
            content="\ni1-racer-body\n",
            idempotency_key=key,
        )
    finally:
        proc.join(timeout=delay_s + 20)
    assert proc.exitcode == 0
    assert raced.get("status_code") == 409
    assert raced.get("reason") == "idempotency_in_flight"
    assert "error" in raced
    body = (root / rel).read_text(encoding="utf-8")
    assert body.count("i1-slow-body") == 1
    assert "i1-racer-body" not in body
    classified = fn(op="read_section", path="", sandbox="cortex", idempotency_key=key)
    assert "error" not in classified, classified
    replay = fn(
        op="append_section",
        path=rel,
        sandbox="cortex",
        section="Body",
        content="\ni1-later-body\n",
        idempotency_key=key,
    )
    assert replay.get("idempotent_replay") is True
    assert replay["written_sha256"] == classified["written_sha256"]
    body = (root / rel).read_text(encoding="utf-8")
    assert body.count("i1-slow-body") == 1
    assert "i1-later-body" not in body


def test_same_key_forty_thread_pairs(md_tool) -> None:
    """Forty same-key thread pairs each leave one copy and one replay."""
    import threading

    for index in range(40):
        key = f"forty-thread-pair-key-{index:02d}"
        marker = f"thr-{index:02d}"
        errors: list[BaseException] = []
        outcomes: list[dict] = []

        def once(key: str = key, marker: str = marker) -> None:
            try:
                outcomes.append(
                    md_tool(
                        op="append_section",
                        path=_REL,
                        sandbox="cortex",
                        section="Body",
                        content=f"\n{marker}\n",
                        idempotency_key=key,
                    )
                )
            except BaseException as exc:  # pragma: no cover - assertion below
                errors.append(exc)

        first = threading.Thread(target=once)
        second = threading.Thread(target=once)
        first.start()
        second.start()
        first.join(timeout=20)
        second.join(timeout=20)
        assert not errors
        assert len(outcomes) == 2
        assert sum(1 for item in outcomes if item.get("idempotent_replay")) == 1
        body = (fs_paths.SANDBOX_ROOT / _REL).read_text(encoding="utf-8")
        assert body.count(marker) == 1


def _forty_process_worker(root_path: str, rel: str, key: str, marker: str) -> None:
    from tools import markdown_tool as mt

    fn = _markdown_fn(Path(root_path))
    mt.record = lambda *_a, **_k: None  # type: ignore[method-assign]
    fn(
        op="append_section",
        path=rel,
        sandbox="cortex",
        section="Body",
        content=f"\n{marker}\n",
        idempotency_key=key,
    )


def test_same_key_forty_process_pairs(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Forty same-key process pairs each leave one copy."""
    root = tmp_path / "files"
    root.mkdir()
    monkeypatch.setattr(fs_paths, "SANDBOX_ROOT", root)
    rel = "notes/inc7/forty-proc.md"
    _seed_markdown(root, rel, _SEED)
    for index in range(40):
        key = f"forty-proc-pair-key-{index:02d}"
        marker = f"prc-{index:02d}"
        args = (str(root), rel, key, marker)
        first = _start_crash_child(_forty_process_worker, args)
        second = _start_crash_child(_forty_process_worker, args)
        first.join(timeout=30)
        second.join(timeout=30)
        assert first.exitcode == 0
        assert second.exitcode == 0
        body = (root / rel).read_text(encoding="utf-8")
        assert body.count(marker) == 1


def _wait_for_path(path: Path, *, timeout_s: float) -> bool:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if path.exists():
            return True
        time.sleep(0.05)
    return False


def _open_fds_for(path: str) -> set[str]:
    import os

    hits: set[str] = set()
    for name in os.listdir("/proc/self/fd"):
        try:
            if os.path.samefile(f"/proc/self/fd/{name}", path):
                hits.add(name)
        except OSError:
            continue
    return hits


def _child_keyed_append_pause_before_rmw(
    root_path: str,
    rel: str,
    key: str,
    content: str,
    seed: str,
    ready_path: str,
    die_path: str,
) -> None:
    """Hold the claim, before the locked read-modify-write, until told to exit."""
    import os

    from tools import markdown_tool as mt

    root = Path(root_path)
    fs_paths.SANDBOX_ROOT = root
    mt._FILES_ROOT = root
    _seed_markdown(root, rel, seed)
    ready = Path(ready_path)
    die = Path(die_path)

    def _pause(dest: Path, transform, **kwargs):  # type: ignore[no-untyped-def]
        ready.write_text("ready", encoding="utf-8")
        deadline = time.monotonic() + 30
        while not die.exists():
            if time.monotonic() > deadline:
                os._exit(2)
            time.sleep(0.05)
        os._exit(0)

    mt.durable_rmw_text = _pause  # type: ignore[method-assign]
    fn = _markdown_fn(root)
    mt.record = lambda *_a, **_k: None  # type: ignore[method-assign]
    mt.durable_rmw_text = _pause  # type: ignore[method-assign]
    fn(
        op="append_section",
        path=rel,
        sandbox="cortex",
        section="Body",
        content=content,
        idempotency_key=key,
    )


def _child_keyed_append_identical_before_lock(
    root_path: str,
    rel: str,
    key: str,
    content: str,
    seed: str,
    ready_path: str,
    die_path: str,
) -> None:
    """Land identical keyless bytes after the preview and before the path lock."""
    import os

    from durable_io.atomic import durable_rmw_text as atomic_rmw
    from markdown_sections import append_section as md_append_section

    from tools import markdown_tool as mt

    root = Path(root_path)
    fs_paths.SANDBOX_ROOT = root
    mt._FILES_ROOT = root
    _seed_markdown(root, rel, seed)
    ready = Path(ready_path)
    die = Path(die_path)

    def _same_append(text: str) -> str:
        updated = md_append_section(text, "Body", content)
        if isinstance(updated, tuple):
            return str(updated[0])
        return str(updated)

    def _gap(dest: Path, transform, **kwargs):  # type: ignore[no-untyped-def]
        atomic_rmw(dest, _same_append)
        ready.write_text("ready", encoding="utf-8")
        deadline = time.monotonic() + 30
        while not die.exists():
            if time.monotonic() > deadline:
                os._exit(2)
            time.sleep(0.05)
        os._exit(0)

    mt.durable_rmw_text = _gap  # type: ignore[method-assign]
    fn = _markdown_fn(root)
    mt.record = lambda *_a, **_k: None  # type: ignore[method-assign]
    mt.durable_rmw_text = _gap  # type: ignore[method-assign]
    fn(
        op="append_section",
        path=rel,
        sandbox="cortex",
        section="Body",
        content=content,
        idempotency_key=key,
    )


def _hold_claim_flock(lock_path: str, ready_path: str, die_path: str) -> None:
    import fcntl
    import os

    fd = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o644)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        Path(ready_path).write_text("ready", encoding="utf-8")
        deadline = time.monotonic() + 30
        while not Path(die_path).exists():
            if time.monotonic() > deadline:
                os._exit(2)
            time.sleep(0.05)
    finally:
        os.close(fd)


def _assert_live_owner_not_landed_then_one_copy(
    *,
    root: Path,
    rel: str,
    key: str,
    marker: str,
    proc: mp.Process,
    die: Path,
    fn,
) -> None:
    try:
        classified = fn(
            op="read_section", path="", sandbox="cortex", idempotency_key=key
        )
        assert classified.get("status_code") == 409, classified
        assert classified.get("reason") == "idempotency_in_flight"
        assert classified.get("error") == "idempotency_in_flight"
        assert "written_sha256" not in classified
    finally:
        die.write_text("die", encoding="utf-8")
        proc.join(timeout=20)
    assert proc.exitcode == 0
    retry = fn(
        op="append_section",
        path=rel,
        sandbox="cortex",
        section="Body",
        content=marker,
        idempotency_key=key,
    )
    body = (root / rel).read_text(encoding="utf-8")
    assert body.count(marker.strip()) == 1, body
    assert retry.get("error") != "idempotency_in_flight"


def test_a1_live_owner_identical_keyless_is_not_landed(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A live owner plus identical keyless bytes must not classify as landed."""
    root = tmp_path / "files"
    root.mkdir()
    monkeypatch.setattr(fs_paths, "SANDBOX_ROOT", root)
    monkeypatch.setattr("tools.markdown_tool._FILES_ROOT", root)
    monkeypatch.setattr("tools.markdown_tool.record", lambda *_a, **_k: None)
    rel = "notes/inc7/a1-live-identical.md"
    key = "a1-live-identical-key-ab"
    marker = "\na1-same-body\n"
    ready = tmp_path / "a1-ready"
    die = tmp_path / "a1-die"
    proc = _start_crash_child(
        _child_keyed_append_pause_before_rmw,
        (str(root), rel, key, marker, _SEED, str(ready), str(die)),
    )
    assert _wait_for_pending_claim(key, timeout_s=20.0)
    assert _wait_for_path(ready, timeout_s=20.0)
    fn = _markdown_fn(root)
    keyless = fn(
        op="append_section",
        path=rel,
        sandbox="cortex",
        section="Body",
        content=marker,
    )
    assert keyless.get("status") == "appended", keyless
    _assert_live_owner_not_landed_then_one_copy(
        root=root, rel=rel, key=key, marker=marker, proc=proc, die=die, fn=fn
    )


def test_a2_identical_keyless_between_preview_and_lock_is_not_landed(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Identical bytes landing between preview and the path lock are not landed."""
    root = tmp_path / "files"
    root.mkdir()
    monkeypatch.setattr(fs_paths, "SANDBOX_ROOT", root)
    monkeypatch.setattr("tools.markdown_tool._FILES_ROOT", root)
    monkeypatch.setattr("tools.markdown_tool.record", lambda *_a, **_k: None)
    rel = "notes/inc7/a2-preview-gap.md"
    key = "a2-preview-gap-key-ab12"
    marker = "\na2-same-body\n"
    ready = tmp_path / "a2-ready"
    die = tmp_path / "a2-die"
    proc = _start_crash_child(
        _child_keyed_append_identical_before_lock,
        (str(root), rel, key, marker, _SEED, str(ready), str(die)),
    )
    assert _wait_for_pending_claim(key, timeout_s=20.0)
    assert _wait_for_path(ready, timeout_s=20.0)
    fn = _markdown_fn(root)
    _assert_live_owner_not_landed_then_one_copy(
        root=root, rel=rel, key=key, marker=marker, proc=proc, die=die, fn=fn
    )


def test_n2_landed_row_raise_closes_claim_fd(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A raise from the landed-row read inside claim acquire leaves no open fd."""
    from tools import _durable_write as durable_write

    root = tmp_path / "files"
    root.mkdir()
    monkeypatch.setattr(fs_paths, "SANDBOX_ROOT", root)
    key = "n2-landed-row-raise-key"
    lock_path = str(durable_write._claim_lock_file(key))
    ready = tmp_path / "n2-ready"
    die = tmp_path / "n2-die"
    proc = _start_crash_child(_hold_claim_flock, (lock_path, str(ready), str(die)))
    assert _wait_for_path(ready, timeout_s=20.0)

    def _boom(_key: str) -> None:
        raise RuntimeError("landed row failed")

    monkeypatch.setattr(durable_write, "_landed_row", _boom)
    before = _open_fds_for(lock_path)
    try:
        with pytest.raises(RuntimeError, match="landed row failed"):
            durable_write._acquire_claim_lock(key, timeout_s=2.0)
        assert _open_fds_for(lock_path) == before
    finally:
        die.write_text("die", encoding="utf-8")
        proc.join(timeout=10)
    assert proc.exitcode == 0


def _path_ops(monkeypatch: pytest.MonkeyPatch, root: Path):
    import tools.filesystem._ops_paths as ops_paths

    monkeypatch.setattr(fs_paths, "SANDBOX_ROOT", root)
    monkeypatch.setattr(ops_paths, "SANDBOX_ROOT", root)
    monkeypatch.setattr(ops_paths, "record", lambda *_a, **_k: None)
    return ops_paths


def _crashed_keyed_file(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    *,
    rel: str,
    key: str,
    marker: str,
):
    root = tmp_path / "files"
    root.mkdir()
    monkeypatch.setattr(fs_paths, "SANDBOX_ROOT", root)
    monkeypatch.setattr("tools.markdown_tool._FILES_ROOT", root)
    monkeypatch.setattr("tools.markdown_tool.record", lambda *_a, **_k: None)
    proc = _start_crash_child(
        _child_keyed_append_exit_before_finalize,
        (str(root), rel, key, marker, _SEED),
    )
    proc.join(timeout=20)
    assert proc.exitcode == 0
    preimage = (root / rel).read_bytes()
    return root, preimage, _path_ops(monkeypatch, root)


def _assert_landed_replay_writes_nothing(
    *,
    fn,
    rel: str,
    key: str,
    pre_sha: str,
    retry_marker: str,
    roots: list[Path],
) -> None:
    classified = fn(op="read_section", path="", sandbox="cortex", idempotency_key=key)
    assert classified.get("error") is None, classified
    assert "sqlite" not in str(classified).lower()
    assert classified.get("written_sha256") == pre_sha
    retry = fn(
        op="append_section",
        path=rel,
        sandbox="cortex",
        section="Body",
        content=retry_marker,
        idempotency_key=key,
    )
    assert retry.get("idempotent_replay") is True, retry
    assert retry.get("written_sha256") == pre_sha
    assert "sqlite" not in str(retry).lower()
    needle = retry_marker.strip()
    for path in roots:
        text = path.read_text(encoding="utf-8") if path.is_file() else ""
        assert needle not in text


def test_c1_copy_over_crashed_keyed_file_stays_classifiable(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A copy onto a crashed keyed write must classify before it replaces bytes."""
    rel = "notes/inc7/c1-copy-dest.md"
    key = "c1-copy-over-pending-key"
    marker = "\nc1-keyed-body\n"
    root, preimage, ops_paths = _crashed_keyed_file(
        monkeypatch, tmp_path, rel=rel, key=key, marker=marker
    )
    src_rel = "notes/inc7/c1-copy-src.md"
    src = root / src_rel
    src.parent.mkdir(parents=True, exist_ok=True)
    src.write_text("c1-copy-source\n", encoding="utf-8")
    copied = ops_paths.copy_file_impl(src_rel, rel)
    assert copied.get("status") == "copied", copied
    assert (root / rel).read_bytes() == src.read_bytes()
    fn = _markdown_fn(root)
    _assert_landed_replay_writes_nothing(
        fn=fn,
        rel=rel,
        key=key,
        pre_sha=content_sha256_hex(preimage),
        retry_marker="\nc1-should-not-duplicate\n",
        roots=[root / rel],
    )


def test_m1_move_over_crashed_keyed_file_stays_classifiable(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A move onto a crashed keyed write must classify before it replaces bytes."""
    rel = "notes/inc7/m1-move-dest.md"
    key = "m1-move-over-pending-key"
    marker = "\nm1-keyed-body\n"
    root, preimage, ops_paths = _crashed_keyed_file(
        monkeypatch, tmp_path, rel=rel, key=key, marker=marker
    )
    src_rel = "notes/inc7/m1-move-src.md"
    src = root / src_rel
    src.write_text("m1-move-source\n", encoding="utf-8")
    source_bytes = src.read_bytes()
    moved = ops_paths.move_file_impl(src_rel, rel)
    assert moved.get("status") == "moved", moved
    assert (root / rel).read_bytes() == source_bytes
    assert not src.exists()
    fn = _markdown_fn(root)
    _assert_landed_replay_writes_nothing(
        fn=fn,
        rel=rel,
        key=key,
        pre_sha=content_sha256_hex(preimage),
        retry_marker="\nm1-should-not-duplicate\n",
        roots=[root / rel],
    )


def test_m2_move_away_crashed_keyed_file_stays_classifiable(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Moving a crashed keyed file away must classify before the source disappears."""
    rel = "notes/inc7/m2-move-src.md"
    key = "m2-move-away-pending-key"
    marker = "\nm2-keyed-body\n"
    root, preimage, ops_paths = _crashed_keyed_file(
        monkeypatch, tmp_path, rel=rel, key=key, marker=marker
    )
    dest_rel = "notes/inc7/m2-moved-away.md"
    moved = ops_paths.move_file_impl(rel, dest_rel)
    assert moved.get("status") == "moved", moved
    assert (root / dest_rel).read_bytes() == preimage
    fn = _markdown_fn(root)
    _assert_landed_replay_writes_nothing(
        fn=fn,
        rel=rel,
        key=key,
        pre_sha=content_sha256_hex(preimage),
        retry_marker="\nm2-should-not-duplicate\n",
        roots=[root / rel, root / dest_rel],
    )
    assert not (root / rel).exists()


def _child_keyed_append_hold_after_write(
    root_path: str,
    rel: str,
    key: str,
    content: str,
    seed: str,
    ready_path: str,
    die_path: str,
) -> None:
    """Land the keyed body, then stay alive in the post-write record before finalize."""
    import os

    from tools import markdown_tool as mt

    root = Path(root_path)
    fs_paths.SANDBOX_ROOT = root
    mt._FILES_ROOT = root
    _seed_markdown(root, rel, seed)
    ready = Path(ready_path)
    die = Path(die_path)

    def _hold(*_a, **_k) -> None:
        ready.write_text("ready", encoding="utf-8")
        deadline = time.monotonic() + 30
        while not die.exists():
            if time.monotonic() > deadline:
                os._exit(2)
            time.sleep(0.05)
        os._exit(0)

    fn = _markdown_fn(root)
    mt.record = _hold  # type: ignore[method-assign]
    fn(
        op="append_section",
        path=rel,
        sandbox="cortex",
        section="Body",
        content=content,
        idempotency_key=key,
    )


def test_c2_copy_while_owner_alive_leaves_file_unchanged(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A live owner blocks the copy until the existing wait, then the file stays."""
    root = tmp_path / "files"
    root.mkdir()
    monkeypatch.setattr(fs_paths, "SANDBOX_ROOT", root)
    monkeypatch.setattr("tools.markdown_tool._FILES_ROOT", root)
    monkeypatch.setattr("tools.markdown_tool.record", lambda *_a, **_k: None)
    ops_paths = _path_ops(monkeypatch, root)
    rel = "notes/inc7/c2-live-copy.md"
    key = "c2-live-owner-copy-key"
    marker = "\nc2-keyed-body\n"
    ready = tmp_path / "c2-ready"
    die = tmp_path / "c2-die"
    proc = _start_crash_child(
        _child_keyed_append_hold_after_write,
        (str(root), rel, key, marker, _SEED, str(ready), str(die)),
    )
    assert _wait_for_path(ready, timeout_s=20.0)
    before = (root / rel).read_bytes()
    src_rel = "notes/inc7/c2-copy-src.md"
    src = root / src_rel
    src.write_text("c2-copy-source\n", encoding="utf-8")
    started = time.monotonic()
    try:
        copied = ops_paths.copy_file_impl(src_rel, rel)
        elapsed = time.monotonic() - started
        assert copied.get("status_code") == 409, copied
        assert copied.get("reason") == "idempotency_in_flight"
        assert copied.get("error") == "idempotency_in_flight"
        assert (root / rel).read_bytes() == before
        assert elapsed >= 8.0
    finally:
        die.write_text("die", encoding="utf-8")
        proc.join(timeout=20)
    assert proc.exitcode == 0
    fn = _markdown_fn(root)
    _assert_landed_replay_writes_nothing(
        fn=fn,
        rel=rel,
        key=key,
        pre_sha=content_sha256_hex(before),
        retry_marker="\nc2-should-not-duplicate\n",
        roots=[root / rel],
    )
