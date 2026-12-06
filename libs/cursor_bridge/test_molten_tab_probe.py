"""Offline tests for per-turn routed model probe (molten.tab diagnostic)."""

from __future__ import annotations

import json
import urllib.request
from pathlib import Path
from unittest.mock import patch

import pytest

from cursor_bridge.molten_applied_settings import (
    _default_agent_host_daemon_root,
    _read_log_tail,
    _routing_lines_in_tail,
)
from cursor_bridge.molten_tab_probe import probe_routed_turn

_ROUTING_MARKER = (
    "@anysphere/agent-host:turn-routing: Selected Agent Host turn runtime"
)

_SESSION = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
_OTHER = "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb"
_GEN1 = "11111111-1111-1111-1111-111111111111"
_GEN2 = "22222222-2222-2222-2222-222222222222"
_GEN3 = "33333333-3333-3333-3333-333333333333"
_MODEL1 = "grok-4.5"
_MODEL2 = "claude-sonnet-5-5"
_MODEL3 = "composer-2.5-fast"

_TOP_KEYS = frozenset(
    {"ok", "verb", "surface", "step", "requested", "observed", "end_state"}
)
_EVIDENCE_KEYS = frozenset({"daemon_log", "error"})
_DAEMON_LOG_KEYS = frozenset(
    {
        "path",
        "tail_start_offset",
        "tail_bytes",
        "session_row_count",
        "byte_offset",
        "line",
    }
)
_NON_OK_STEPS = (
    "invalid_session_id",
    "invalid_turn_selector",
    "daemon_log_missing",
    "no_routing_line",
    "generation_not_found",
    "routing_row_incomplete",
    "internal_error",
)


def _routing_line(
    *, session_id: str, generation_id: str, model_id: str, ts: str | None = None
) -> str:
    body = (
        f'{{"conversationId":"{session_id}","generationUUID":"{generation_id}",'
        f'"modelId":"{model_id}"}}'
    )
    prefix = f"{ts} " if ts else ""
    return f"{prefix}{_ROUTING_MARKER} {body}"


def _write_fixture_log(path: Path) -> None:
    """Three rows for ``_SESSION``, interleaved with one row for ``_OTHER``."""
    lines = [
        _routing_line(session_id=_OTHER, generation_id="other-gen", model_id="gpt-5"),
        _routing_line(session_id=_SESSION, generation_id=_GEN1, model_id=_MODEL1),
        "2026-12-05T01:00:00.000Z INFO noise between turns",
        _routing_line(session_id=_SESSION, generation_id=_GEN2, model_id=_MODEL2),
        _routing_line(session_id=_OTHER, generation_id="other-gen-2", model_id="gpt-5"),
        _routing_line(session_id=_SESSION, generation_id=_GEN3, model_id=_MODEL3),
    ]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


@pytest.fixture
def fixture_log(tmp_path: Path) -> Path:
    log = tmp_path / "daemon.log"
    _write_fixture_log(log)
    return log


def test_by_generation_id_each_turn(fixture_log: Path) -> None:
    for gen, model in (
        (_GEN1, _MODEL1),
        (_GEN2, _MODEL2),
        (_GEN3, _MODEL3),
    ):
        out = probe_routed_turn(
            _SESSION, {"generation_id": gen}, daemon_log=fixture_log
        )
        assert out["ok"] is True
        assert out["step"] == "routed_turn_read"
        assert out["observed"]["model"] == model
        assert out["observed"]["generation_id"] == gen
    spaced = f"  {_GEN2}  "
    out = probe_routed_turn(
        _SESSION, {"generation_id": spaced}, daemon_log=fixture_log
    )
    assert out["observed"]["generation_id"] == _GEN2
    assert out["observed"]["model"] == _MODEL2


def test_latest_is_last_in_file_order(fixture_log: Path) -> None:
    out = probe_routed_turn(_SESSION, {"latest": True}, daemon_log=fixture_log)
    assert out["ok"] is True
    assert out["observed"]["generation_id"] == _GEN3
    assert out["observed"]["model"] == _MODEL3


def test_ignores_other_sessions(fixture_log: Path) -> None:
    out = probe_routed_turn(_OTHER, {"latest": True}, daemon_log=fixture_log)
    assert out["ok"] is True
    assert out["observed"]["generation_id"] == "other-gen-2"
    assert out["observed"]["model"] == "gpt-5"


@pytest.mark.parametrize(
    "session_id",
    ["", "   ", None],
)
def test_invalid_session_id(session_id: object, fixture_log: Path) -> None:
    out = probe_routed_turn(
        session_id,  # type: ignore[arg-type]
        {"latest": True},
        daemon_log=fixture_log,
    )
    assert out["step"] == "invalid_session_id"
    assert out["ok"] is False
    ev = out["evidence"]["daemon_log"]
    assert ev == dict.fromkeys(_DAEMON_LOG_KEYS, None)


@pytest.mark.parametrize(
    "turn",
    [
        "not-a-dict",
        {},
        {"generation_id": "g", "latest": True},
        {"unknown": True},
        {"send_started_at": "2026-01-01T00:00:00Z"},
        {"generation_id": ""},
        {"generation_id": 5},
        {"latest": False},
        {"latest": 1},
    ],
)
def test_invalid_turn_selector_shapes(turn: object, fixture_log: Path) -> None:
    out = probe_routed_turn(_SESSION, turn, daemon_log=fixture_log)  # type: ignore[arg-type]
    assert out["step"] == "invalid_turn_selector"
    assert out["evidence"]["daemon_log"] == dict.fromkeys(_DAEMON_LOG_KEYS, None)


def test_daemon_log_missing(tmp_path: Path) -> None:
    missing = tmp_path / "nope.log"
    out = probe_routed_turn(
        _SESSION, {"latest": True}, daemon_log=missing
    )
    assert out["step"] == "daemon_log_missing"
    ev = out["evidence"]["daemon_log"]
    assert ev["path"] == str(missing)
    assert ev["tail_start_offset"] is None
    assert ev["tail_bytes"] is None
    assert ev["session_row_count"] is None
    assert ev["byte_offset"] is None
    assert ev["line"] is None


def test_no_routing_line(tmp_path: Path) -> None:
    log = tmp_path / "daemon.log"
    log.write_text("no routing here\n", encoding="utf-8")
    for turn in ({"generation_id": _GEN1}, {"latest": True}):
        out = probe_routed_turn(_SESSION, turn, daemon_log=log)
        assert out["step"] == "no_routing_line"
        ev = out["evidence"]["daemon_log"]
        assert ev["session_row_count"] == 0
        assert ev["tail_bytes"] is not None
        assert ev["tail_start_offset"] is not None


def test_generation_not_found(fixture_log: Path) -> None:
    out = probe_routed_turn(
        _SESSION,
        {"generation_id": "00000000-0000-0000-0000-000000000000"},
        daemon_log=fixture_log,
    )
    assert out["step"] == "generation_not_found"
    ev = out["evidence"]["daemon_log"]
    assert ev["tail_start_offset"] is not None
    assert ev["session_row_count"] == 3


def test_duplicate_generation_rows_take_last(tmp_path: Path) -> None:
    log = tmp_path / "daemon.log"
    log.write_text(
        "\n".join(
            [
                _routing_line(
                    session_id=_SESSION, generation_id=_GEN1, model_id=_MODEL1
                ),
                _routing_line(
                    session_id=_SESSION, generation_id=_GEN1, model_id=_MODEL2
                ),
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    out = probe_routed_turn(
        _SESSION, {"generation_id": _GEN1}, daemon_log=log
    )
    assert out["ok"] is True
    assert out["observed"]["model"] == _MODEL2
    assert out["observed"]["routing_row_count"] == 2


def test_routing_row_incomplete(tmp_path: Path) -> None:
    log = tmp_path / "daemon.log"
    body = f'{{"conversationId":"{_SESSION}","generationUUID":"{_GEN1}"}}'
    log.write_text(f"{_ROUTING_MARKER} {body}\n", encoding="utf-8")
    out = probe_routed_turn(_SESSION, {"generation_id": _GEN1}, daemon_log=log)
    assert out["step"] == "routing_row_incomplete"
    assert out["evidence"]["daemon_log"]["byte_offset"] is not None
    assert out["evidence"]["daemon_log"]["line"] is not None

    log.write_text(
        _routing_line(session_id=_SESSION, generation_id=_GEN1, model_id="   ")
        + "\n",
        encoding="utf-8",
    )
    assert (
        probe_routed_turn(_SESSION, {"generation_id": _GEN1}, daemon_log=log)[
            "step"
        ]
        == "routing_row_incomplete"
    )

    body_num = (
        f'{{"conversationId":"{_SESSION}","generationUUID":"{_GEN1}",'
        f'"modelId":5}}'
    )
    log.write_text(f"{_ROUTING_MARKER} {body_num}\n", encoding="utf-8")
    assert (
        probe_routed_turn(_SESSION, {"generation_id": _GEN1}, daemon_log=log)[
            "step"
        ]
        == "routing_row_incomplete"
    )

    body_empty_gen = (
        f'{{"conversationId":"{_SESSION}","generationUUID":"","modelId":"m"}}'
    )
    log.write_text(f"{_ROUTING_MARKER} {body_empty_gen}\n", encoding="utf-8")
    out_latest = probe_routed_turn(_SESSION, {"latest": True}, daemon_log=log)
    assert out_latest["step"] == "routing_row_incomplete"
    assert out_latest["evidence"]["daemon_log"]["byte_offset"] is not None


def test_internal_error_never_raises(
    fixture_log: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import cursor_bridge.molten_tab_probe as mod

    tail, start = _read_log_tail(fixture_log)

    def _boom(*_a: object, **_k: object) -> list[dict[str, object]]:
        raise RuntimeError("tail parse failed")

    monkeypatch.setattr(mod, "_routing_lines_in_tail", _boom)
    out = probe_routed_turn(
        _SESSION, {"latest": True}, daemon_log=fixture_log
    )
    assert out["step"] == "internal_error"
    assert out["evidence"]["error"]["type"] == "RuntimeError"
    assert "tail parse failed" in out["evidence"]["error"]["message"]
    ev = out["evidence"]["daemon_log"]
    assert ev["path"] == str(fixture_log)
    assert ev["tail_start_offset"] == start
    assert ev["tail_bytes"] == len(tail)
    assert ev["byte_offset"] is None
    assert ev["line"] is None
    json.dumps(out)


def _deeply_nested_list(depth: int) -> list[object]:
    inner: list[object] = []
    cur: list[object] = inner
    for _ in range(depth):
        nxt: list[object] = []
        cur.append(nxt)
        cur = nxt
    return inner


def test_probe_never_raises_deeply_nested_turn(fixture_log: Path) -> None:
    out = probe_routed_turn(_SESSION, _deeply_nested_list(100_000))  # type: ignore[arg-type]
    assert out["step"] in _NON_OK_STEPS
    json.dumps(out)


def test_probe_never_raises_dict_subclass_items_raises(fixture_log: Path) -> None:
    class ItemsRaises(dict[str, object]):
        def items(self) -> object:
            raise RuntimeError("items broke")

    out = probe_routed_turn(
        _SESSION,
        ItemsRaises([("latest", True)]),
        daemon_log=fixture_log,
    )
    assert out["step"] == "routed_turn_read"
    assert isinstance(out["requested"]["turn"], str)
    json.dumps(out)


def test_probe_never_raises_dict_subclass_iter_raises(fixture_log: Path) -> None:
    class IterRaises(dict[str, object]):
        def __iter__(self) -> object:
            raise RuntimeError("iter broke")

    out = probe_routed_turn(
        _SESSION, IterRaises(latest=True), daemon_log=fixture_log
    )
    assert out["step"] == "invalid_turn_selector"
    json.dumps(out)


def test_probe_never_raises_non_serialisable_session_id(fixture_log: Path) -> None:
    class Token:
        def __repr__(self) -> str:
            return "<Token>"

    out = probe_routed_turn(Token(), {"latest": True}, daemon_log=fixture_log)  # type: ignore[arg-type]
    assert out["step"] == "invalid_session_id"
    assert out["requested"]["session_id"] == "<Token>"
    json.dumps(out)


def test_probe_never_raises_repr_raises_on_turn(fixture_log: Path) -> None:
    class BadRepr:
        def __repr__(self) -> str:
            raise RuntimeError("repr failed")

    out = probe_routed_turn(_SESSION, BadRepr(), daemon_log=fixture_log)  # type: ignore[arg-type]
    assert out["step"] == "invalid_turn_selector"
    assert out["requested"]["turn"] == "<unrepresentable>"
    json.dumps(out)


def test_probe_never_raises_exc_str_raises(
    fixture_log: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import cursor_bridge.molten_tab_probe as mod

    class BadStrError(RuntimeError):
        def __str__(self) -> str:
            raise RuntimeError("str broke")

    def _boom(*_a: object, **_k: object) -> list[dict[str, object]]:
        raise BadStrError("inner")

    monkeypatch.setattr(mod, "_routing_lines_in_tail", _boom)
    out = probe_routed_turn(
        _SESSION, {"latest": True}, daemon_log=fixture_log
    )
    assert out["step"] == "internal_error"
    assert out["evidence"]["error"]["message"] == "<message unavailable>"
    json.dumps(out)


def test_stored_generation_uuid_no_str_coercion(tmp_path: Path) -> None:
    log = tmp_path / "daemon.log"
    body = (
        f'{{"conversationId":"{_SESSION}","generationUUID":5,"modelId":"m"}}'
    )
    log.write_text(f"{_ROUTING_MARKER} {body}\n", encoding="utf-8")
    out = probe_routed_turn(_SESSION, {"generation_id": "5"}, daemon_log=log)
    assert out["step"] == "generation_not_found"


def test_non_ok_envelopes_json_serializable(fixture_log: Path, tmp_path: Path) -> None:
    samples: list[dict[str, object]] = []
    samples.append(probe_routed_turn("", {"latest": True}, daemon_log=fixture_log))
    samples.append(
        probe_routed_turn(_SESSION, {"bad": 1}, daemon_log=fixture_log)  # type: ignore[arg-type]
    )
    samples.append(
        probe_routed_turn(
            _SESSION,
            {"latest": True},
            daemon_log=tmp_path / "missing.log",
        )
    )
    empty = tmp_path / "empty.log"
    empty.write_text("x\n", encoding="utf-8")
    samples.append(
        probe_routed_turn(_SESSION, {"latest": True}, daemon_log=empty)
    )
    samples.append(
        probe_routed_turn(
            _SESSION,
            {"generation_id": "00000000-0000-0000-0000-000000000000"},
            daemon_log=fixture_log,
        )
    )
    bad = tmp_path / "bad.log"
    bad.write_text(
        f'{_ROUTING_MARKER} {{"conversationId":"{_SESSION}","generationUUID":"g"}}'
        "\n",
        encoding="utf-8",
    )
    samples.append(probe_routed_turn(_SESSION, {"latest": True}, daemon_log=bad))
    import cursor_bridge.molten_tab_probe as mod

    with patch.object(mod, "_routing_lines_in_tail", side_effect=RuntimeError("x")):
        samples.append(
            probe_routed_turn(_SESSION, {"latest": True}, daemon_log=fixture_log)
        )
    for sample in samples:
        assert sample.get("ok") is False
        json.dumps(sample)


def test_envelope_keys(fixture_log: Path, tmp_path: Path) -> None:
    ok = probe_routed_turn(
        _SESSION, {"latest": True}, daemon_log=fixture_log
    )
    assert set(ok.keys()) == _TOP_KEYS
    assert "evidence" not in ok
    assert ok["end_state"]["attempts"] == 1

    # invalid_session_id
    r = probe_routed_turn("", {"latest": True}, daemon_log=fixture_log)
    _assert_failure_envelope(r)

    r = probe_routed_turn(
        _SESSION, {"nope": 1}, daemon_log=fixture_log
    )  # type: ignore[arg-type]
    _assert_failure_envelope(r)

    missing = tmp_path / "missing.log"
    r = probe_routed_turn(_SESSION, {"latest": True}, daemon_log=missing)
    _assert_failure_envelope(r)

    empty = tmp_path / "empty.log"
    empty.write_text("x\n", encoding="utf-8")
    r = probe_routed_turn(_SESSION, {"latest": True}, daemon_log=empty)
    _assert_failure_envelope(r)

    r = probe_routed_turn(
        _SESSION,
        {"generation_id": "00000000-0000-0000-0000-000000000000"},
        daemon_log=fixture_log,
    )
    _assert_failure_envelope(r)

    bad = tmp_path / "bad.log"
    bad.write_text(
        f'{_ROUTING_MARKER} {{"conversationId":"{_SESSION}","generationUUID":"g"}}'
        "\n",
        encoding="utf-8",
    )
    r = probe_routed_turn(_SESSION, {"latest": True}, daemon_log=bad)
    _assert_failure_envelope(r)

    import cursor_bridge.molten_tab_probe as mod

    with patch.object(mod, "_read_log_tail", side_effect=OSError("read fail")):
        r = probe_routed_turn(
            _SESSION, {"latest": True}, daemon_log=fixture_log
        )
    _assert_failure_envelope(r)
    assert r["step"] == "internal_error"


def _assert_failure_envelope(result: dict[str, object]) -> None:
    assert set(result.keys()) == _TOP_KEYS | {"evidence"}
    ev = result["evidence"]
    assert set(ev.keys()) == _EVIDENCE_KEYS
    assert set(ev["daemon_log"].keys()) == _DAEMON_LOG_KEYS
    assert result["step"] in _NON_OK_STEPS


def test_private_helpers_importable() -> None:
    assert callable(_read_log_tail)
    assert callable(_routing_lines_in_tail)
    assert callable(_default_agent_host_daemon_root)


def test_opens_no_database_and_no_network(
    fixture_log: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import sqlite3

    def _no_sqlite(*_a: object, **_k: object) -> None:
        raise AssertionError("sqlite3.connect must not run")

    def _no_urlopen(*_a: object, **_k: object) -> None:
        raise AssertionError("urlopen must not run")

    monkeypatch.setattr(sqlite3, "connect", _no_sqlite)
    monkeypatch.setattr(urllib.request, "urlopen", _no_urlopen)
    out = probe_routed_turn(
        _SESSION, {"latest": True}, daemon_log=fixture_log
    )
    assert out["ok"] is True


def test_default_daemon_log_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = tmp_path / "agent-host"
    root.mkdir()
    log = root / "daemon.log"
    _write_fixture_log(log)
    import cursor_bridge.molten_tab_probe as mod

    monkeypatch.setattr(mod, "_default_agent_host_daemon_root", lambda: root)
    out = probe_routed_turn(_SESSION, {"latest": True})
    assert out["ok"] is True
    assert out["observed"]["model"] == _MODEL3
