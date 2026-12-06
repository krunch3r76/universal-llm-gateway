"""Offline tests for molten-tab-confirm-model-v1 (``confirm_routed_model``)."""

from __future__ import annotations

import json
import sqlite3
import urllib.request
from pathlib import Path
from typing import Any

import pytest

from cursor_bridge.molten_tab_model_confirm import (
    _PRODUCTION_SUFFIX_TABLE,
    confirm_routed_model,
)

_ROUTING_MARKER = (
    "@anysphere/agent-host:turn-routing: Selected Agent Host turn runtime"
)

_SESSION = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
_GEN_BASELINE = "11111111-1111-1111-1111-111111111111"
_GEN_B = "22222222-2222-2222-2222-222222222222"
_GEN_C = "33333333-3333-3333-3333-333333333333"
_MODEL_X = "grok-4.7"
_MODEL_Y = "claude-sonnet-5-5"
_MODEL_B = "grok-4.5"
_MODEL_C = "composer-2.5"


def _routing_line(*, session_id: str, generation_id: str, model_id: str) -> str:
    body = json.dumps(
        {
            "conversationId": session_id,
            "generationUUID": generation_id,
            "modelId": model_id,
        },
        separators=(",", ":"),
    )
    return f"{_ROUTING_MARKER} {body}"


def _write_log(path: Path, *lines: str) -> None:
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def _eval_returning(latest_id: Any) -> Any:
    def _fn(_expr: str) -> dict[str, Any]:
        return {"ok": True, "requestId": latest_id}

    return _fn


@pytest.mark.offline
def test_a1_deliberate_mismatch(tmp_path: Path) -> None:
    log = tmp_path / "daemon.log"
    _write_log(log, _routing_line(session_id=_SESSION, generation_id=_GEN_B, model_id=_MODEL_Y))
    out = confirm_routed_model(
        _SESSION,
        {"model": _MODEL_X},
        evaluate_js=_eval_returning(_GEN_B),
        baseline_request_id=_GEN_BASELINE,
        daemon_log=log,
    )
    assert out["step"] == "confirmed_mismatch"
    assert out["ok"] is False
    assert out["observed"]["model_confirmed"] == "mismatched"
    assert out["end_state"]["reached"] is True


@pytest.mark.offline
def test_a2_stale_id(tmp_path: Path) -> None:
    log = tmp_path / "daemon.log"
    _write_log(log, _routing_line(session_id=_SESSION, generation_id=_GEN_B, model_id=_MODEL_X))
    out = confirm_routed_model(
        _SESSION,
        {"model": _MODEL_X},
        evaluate_js=_eval_returning(_GEN_BASELINE),
        baseline_request_id=_GEN_BASELINE,
        daemon_log=log,
    )
    assert out["step"] == "unconfirmed_stale_id"
    assert out["ok"] is True
    assert out["observed"]["model_confirmed"] == "unconfirmable"
    assert out["observed"]["model_confirmed"] != "mismatched"
    assert out["end_state"]["reached"] is False


@pytest.mark.offline
def test_a3_id_absent_from_routing_lines(tmp_path: Path) -> None:
    log = tmp_path / "daemon.log"
    _write_log(log, "noise only\n")
    out = confirm_routed_model(
        _SESSION,
        {"model": _MODEL_X},
        evaluate_js=_eval_returning(_GEN_B),
        baseline_request_id=_GEN_BASELINE,
        daemon_log=log,
    )
    assert out["step"] == "unconfirmed_id_absent"
    assert out["observed"]["model_confirmed"] == "unconfirmable"
    assert out["end_state"]["reached"] is False


@pytest.mark.offline
@pytest.mark.parametrize(
    "latest",
    [
        pytest.param({"ok": False, "reason": "boom"}, id="ok_false"),
        pytest.param({"ok": True, "requestId": 5}, id="non_string"),
        pytest.param({"ok": True, "requestId": ""}, id="empty_string"),
    ],
)
def test_a4_unconfirmed_no_id(tmp_path: Path, latest: dict[str, Any]) -> None:
    log = tmp_path / "daemon.log"
    _write_log(log, _routing_line(session_id=_SESSION, generation_id=_GEN_B, model_id=_MODEL_X))

    def _eval(_expr: str) -> dict[str, Any]:
        if latest.get("ok") is False:
            raise RuntimeError("latest threw")
        return latest

    out = confirm_routed_model(
        _SESSION,
        {"model": _MODEL_X},
        evaluate_js=_eval,
        baseline_request_id=_GEN_BASELINE,
        daemon_log=log,
    )
    assert out["step"] == "unconfirmed_no_id"
    assert out["ok"] is True
    assert out["end_state"]["reached"] is False


@pytest.mark.offline
def test_a5_known_suffix_normalizes_via_injected_table(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import cursor_bridge.molten_tab_model_confirm as mod

    monkeypatch.setattr(mod, "_PRODUCTION_SUFFIX_TABLE", ("-high",))
    monkeypatch.setattr(mod, "_decoration_suffix_table", lambda: ("-high",))
    log = tmp_path / "daemon.log"
    _write_log(log, _routing_line(session_id=_SESSION, generation_id=_GEN_B, model_id=_MODEL_X))
    out = confirm_routed_model(
        _SESSION,
        {"model": f"{_MODEL_X}-high"},
        evaluate_js=_eval_returning(_GEN_B),
        baseline_request_id=_GEN_BASELINE,
        daemon_log=log,
    )
    assert out["step"] == "confirmed_match"
    assert out["observed"]["model_confirmed"] == "confirmed"
    assert _PRODUCTION_SUFFIX_TABLE == ()


@pytest.mark.offline
def test_a6_unknown_decoration_no_strip(tmp_path: Path) -> None:
    log = tmp_path / "daemon.log"
    _write_log(log, _routing_line(session_id=_SESSION, generation_id=_GEN_B, model_id=_MODEL_X))
    out = confirm_routed_model(
        _SESSION,
        {"model": f"{_MODEL_X}-thinking-high"},
        evaluate_js=_eval_returning(_GEN_B),
        baseline_request_id=_GEN_BASELINE,
        daemon_log=log,
    )
    assert out["step"] == "unconfirmed_unknown_decoration"
    assert out["ok"] is True
    assert out["end_state"]["reached"] is False


@pytest.mark.offline
def test_a7_effort_and_fast_unconfirmable_when_model_confirms(tmp_path: Path) -> None:
    log = tmp_path / "daemon.log"
    _write_log(log, _routing_line(session_id=_SESSION, generation_id=_GEN_B, model_id=_MODEL_X))
    out = confirm_routed_model(
        _SESSION,
        {"model": _MODEL_X, "effort": "high", "fast": True},
        evaluate_js=_eval_returning(_GEN_B),
        baseline_request_id=_GEN_BASELINE,
        daemon_log=log,
    )
    assert out["step"] == "confirmed_match"
    assert out["observed"]["per_field"]["effort"]["verdict"] == "unconfirmable"
    assert "silent" in str(out["observed"]["per_field"]["effort"]["source"])
    assert out["observed"]["per_field"]["fast"]["verdict"] == "unconfirmable"


@pytest.mark.offline
def test_a8_alias_unresolved_without_resolver(tmp_path: Path) -> None:
    log = tmp_path / "daemon.log"
    _write_log(log, _routing_line(session_id=_SESSION, generation_id=_GEN_B, model_id=_MODEL_X))
    calls = {"n": 0}

    def _eval(_expr: str) -> dict[str, Any]:
        calls["n"] += 1
        return {"ok": True, "requestId": _GEN_B}

    out = confirm_routed_model(
        _SESSION,
        {"duty": "hop.successor"},
        evaluate_js=_eval,
        baseline_request_id=_GEN_BASELINE,
        daemon_log=log,
        resolve_duty=None,
    )
    assert out["step"] == "alias_unresolved"
    assert out["ok"] is False
    assert calls["n"] == 0


@pytest.mark.offline
@pytest.mark.parametrize("case", ["get_raises", "bad_log_json"])
def test_a9_never_raises(tmp_path: Path, case: str) -> None:
    log = tmp_path / "daemon.log"
    if case == "bad_log_json":
        log.write_text(f"{_ROUTING_MARKER} not-json\n", encoding="utf-8")
        evaluate: Any = _eval_returning(_GEN_B)
        requested: Any = {"model": _MODEL_X}
    else:

        class GetRaises(dict):
            def get(self, key: str, default: Any = None) -> Any:
                raise RuntimeError("get broke")

        evaluate = _eval_returning(_GEN_B)
        requested = GetRaises([("model", _MODEL_X)])

    out = confirm_routed_model(
        _SESSION,
        requested,
        evaluate_js=evaluate,
        baseline_request_id=_GEN_BASELINE,
        daemon_log=log,
    )
    expected = {
        "get_raises": "invalid_model_id",
        "bad_log_json": "unconfirmed_id_absent",
    }[case]
    assert out["step"] == expected
    assert out["observed"]["model_confirmed"] == "unconfirmable"
    assert out["end_state"]["reached"] is False
    json.dumps(out)


@pytest.mark.offline
def test_a10_offline_hermetic_defaults(tmp_path: Path) -> None:
    """A10 is satisfied by this module's test layout (tmp_path, injected evaluate_js)."""
    log = tmp_path / "daemon.log"
    _write_log(log, _routing_line(session_id=_SESSION, generation_id=_GEN_B, model_id=_MODEL_X))
    out = confirm_routed_model(
        _SESSION,
        {"model": _MODEL_X},
        evaluate_js=_eval_returning(_GEN_B),
        baseline_request_id=_GEN_BASELINE,
        daemon_log=log,
    )
    assert out["step"] == "confirmed_match"


@pytest.mark.offline
def test_a11_concurrency_latest_wins_not_mine_caller_attribution_out_of_scope(
    tmp_path: Path,
) -> None:
    log = tmp_path / "daemon.log"
    _write_log(
        log,
        _routing_line(session_id=_SESSION, generation_id=_GEN_B, model_id=_MODEL_B),
        _routing_line(session_id=_SESSION, generation_id=_GEN_C, model_id=_MODEL_C),
    )
    out = confirm_routed_model(
        _SESSION,
        {"model": _MODEL_B},
        evaluate_js=_eval_returning(_GEN_C),
        baseline_request_id=_GEN_BASELINE,
        daemon_log=log,
    )
    assert out["step"] == "confirmed_mismatch"
    assert out["observed"]["model_observed"]["slug"] == _MODEL_C
    assert out["observed"]["request_id"] == _GEN_C


@pytest.mark.offline
def test_a12_no_baseline(tmp_path: Path) -> None:
    log = tmp_path / "daemon.log"
    _write_log(log, _routing_line(session_id=_SESSION, generation_id=_GEN_B, model_id=_MODEL_X))
    calls = {"n": 0}

    def _eval(_expr: str) -> dict[str, Any]:
        calls["n"] += 1
        return {"ok": True, "requestId": _GEN_B}

    out = confirm_routed_model(
        _SESSION,
        {"model": _MODEL_X},
        evaluate_js=_eval,
        baseline_request_id=None,
        daemon_log=log,
    )
    assert out["step"] == "unconfirmed_no_baseline"
    assert out["ok"] is True
    assert out["observed"]["model_confirmed"] == "unconfirmable"
    assert out["end_state"]["reached"] is False
    assert calls["n"] == 0


@pytest.mark.offline
@pytest.mark.parametrize(
    "step",
    [
        "unconfirmed_stale_id",
        "unconfirmed_id_absent",
        "unconfirmed_no_baseline",
        "unconfirmed_unknown_decoration",
    ],
)
def test_a13_unconfirmed_end_state_not_reached(
    tmp_path: Path, step: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    log = tmp_path / "daemon.log"
    _write_log(log, _routing_line(session_id=_SESSION, generation_id=_GEN_B, model_id=_MODEL_X))

    if step == "unconfirmed_stale_id":
        kwargs = {
            "evaluate_js": _eval_returning(_GEN_BASELINE),
            "baseline_request_id": _GEN_BASELINE,
        }
    elif step == "unconfirmed_id_absent":
        kwargs = {
            "evaluate_js": _eval_returning(_GEN_B),
            "baseline_request_id": _GEN_BASELINE,
        }
        log.write_text("noise\n", encoding="utf-8")
    elif step == "unconfirmed_no_baseline":
        kwargs = {"evaluate_js": _eval_returning(_GEN_B), "baseline_request_id": None}
    else:
        import cursor_bridge.molten_tab_model_confirm as mod

        kwargs = {
            "evaluate_js": _eval_returning(_GEN_B),
            "baseline_request_id": _GEN_BASELINE,
        }
        monkeypatch.setattr(
            mod,
            "_decoration_suffix_table",
            lambda: (),
        )
        out = confirm_routed_model(
            _SESSION,
            {"model": f"{_MODEL_X}-thinking-high"},
            daemon_log=log,
            **kwargs,
        )
        assert out["step"] == step
        assert out["ok"] is True
        assert out["end_state"]["reached"] is False
        assert out["end_state"]["name"] == "routed_model_confirmed"
        return

    out = confirm_routed_model(
        _SESSION,
        {"model": _MODEL_X},
        daemon_log=log,
        **kwargs,
    )
    assert out["step"] == step
    assert out["ok"] is True
    assert out["observed"]["model_confirmed"] == "unconfirmable"
    assert out["end_state"]["reached"] is False
    assert out["end_state"]["name"] == "routed_model_confirmed"


@pytest.mark.offline
def test_confirmed_match_serialization_literal(tmp_path: Path) -> None:
    log = tmp_path / "daemon.log"
    _write_log(log, _routing_line(session_id=_SESSION, generation_id=_GEN_B, model_id=_MODEL_X))
    out = confirm_routed_model(
        _SESSION,
        {"model": _MODEL_X},
        evaluate_js=_eval_returning(_GEN_B),
        baseline_request_id=_GEN_BASELINE,
        daemon_log=log,
    )
    assert out["observed"]["evidence"] == {"serialization": "caller_asserted"}


@pytest.mark.offline
def test_no_sqlite_or_network(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    log = tmp_path / "daemon.log"
    _write_log(log, _routing_line(session_id=_SESSION, generation_id=_GEN_B, model_id=_MODEL_X))

    def _no_sqlite(*_a: object, **_k: object) -> None:
        raise AssertionError("sqlite3.connect must not run")

    def _no_urlopen(*_a: object, **_k: object) -> None:
        raise AssertionError("urlopen must not run")

    monkeypatch.setattr(sqlite3, "connect", _no_sqlite)
    monkeypatch.setattr(urllib.request, "urlopen", _no_urlopen)
    out = confirm_routed_model(
        _SESSION,
        {"model": _MODEL_X},
        evaluate_js=_eval_returning(_GEN_B),
        baseline_request_id=_GEN_BASELINE,
        daemon_log=log,
    )
    assert out["step"] == "confirmed_match"


@pytest.mark.offline
def test_verb_and_surface(tmp_path: Path) -> None:
    log = tmp_path / "daemon.log"
    _write_log(log, _routing_line(session_id=_SESSION, generation_id=_GEN_B, model_id=_MODEL_X))
    out = confirm_routed_model(
        _SESSION,
        {"model": _MODEL_X},
        evaluate_js=_eval_returning(_GEN_B),
        baseline_request_id=_GEN_BASELINE,
        daemon_log=log,
    )
    assert out["verb"] == "molten-tab-confirm-model-v1"
    assert out["surface"] == "molten.tab"


@pytest.mark.offline
def test_internal_error_never_raises(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import cursor_bridge.molten_tab_model_confirm as mod

    log = tmp_path / "daemon.log"
    _write_log(log, _routing_line(session_id=_SESSION, generation_id=_GEN_B, model_id=_MODEL_X))

    def _boom(*_a: object, **_k: object) -> tuple[bytes, int]:
        raise RuntimeError("read fail")

    monkeypatch.setattr(mod, "_read_log_tail", _boom)
    out = confirm_routed_model(
        _SESSION,
        {"model": _MODEL_X},
        evaluate_js=_eval_returning(_GEN_B),
        baseline_request_id=_GEN_BASELINE,
        daemon_log=log,
    )
    assert out["step"] == "internal_error"
    assert out["ok"] is False


@pytest.mark.offline
@pytest.mark.parametrize(
    "requested",
    [
        pytest.param({}, id="neither"),
        pytest.param({"model": _MODEL_X, "duty": "critic"}, id="both"),
        pytest.param({"model": _MODEL_X, "duty": ""}, id="both_duty_empty"),
        pytest.param({"model": _MODEL_X, "duty": None}, id="both_duty_none"),
        pytest.param({"model": None, "duty": "critic"}, id="both_model_none"),
    ],
)
def test_a14_invalid_model_id_both_or_neither(
    tmp_path: Path, requested: dict[str, Any]
) -> None:
    log = tmp_path / "daemon.log"
    _write_log(log, _routing_line(session_id=_SESSION, generation_id=_GEN_B, model_id=_MODEL_X))
    calls = {"n": 0}

    def _eval(_expr: str) -> dict[str, Any]:
        calls["n"] += 1
        return {"ok": True, "requestId": _GEN_B}

    out = confirm_routed_model(
        _SESSION,
        requested,
        evaluate_js=_eval,
        baseline_request_id=_GEN_BASELINE,
        daemon_log=log,
    )
    assert out["step"] == "invalid_model_id"
    assert out["ok"] is False
    assert calls["n"] == 0


@pytest.mark.offline
def test_a15_model_path_never_calls_resolve_duty(tmp_path: Path) -> None:
    log = tmp_path / "daemon.log"
    _write_log(log, _routing_line(session_id=_SESSION, generation_id=_GEN_B, model_id=_MODEL_X))
    calls = {"n": 0}

    def _resolver(_key: str) -> dict[str, str]:
        calls["n"] += 1
        return {"slug": "other-model"}

    out = confirm_routed_model(
        _SESSION,
        {"model": _MODEL_X},
        evaluate_js=_eval_returning(_GEN_B),
        baseline_request_id=_GEN_BASELINE,
        daemon_log=log,
        resolve_duty=_resolver,
    )
    assert calls["n"] == 0
    assert out["step"] == "confirmed_match"


_OTHER_SESSION = "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb"


@pytest.mark.offline
@pytest.mark.parametrize(
    "baseline",
    [
        pytest.param({"ok": True, "requestId": _GEN_BASELINE}, id="dict"),
        pytest.param(123, id="int"),
        pytest.param("", id="empty"),
        pytest.param("   ", id="blank"),
    ],
)
def test_a12b_unusable_baseline_is_no_baseline(tmp_path: Path, baseline: Any) -> None:
    log = tmp_path / "daemon.log"
    _write_log(log, _routing_line(session_id=_SESSION, generation_id=_GEN_BASELINE, model_id=_MODEL_X))
    out = confirm_routed_model(
        _SESSION,
        {"model": _MODEL_X},
        evaluate_js=_eval_returning(_GEN_BASELINE),
        baseline_request_id=baseline,
        daemon_log=log,
    )
    assert out["step"] == "unconfirmed_no_baseline"
    assert out["ok"] is True
    assert out["observed"]["model_confirmed"] == "unconfirmable"
    assert out["end_state"]["reached"] is False


@pytest.mark.offline
def test_join_by_generation_uuid_not_file_order(tmp_path: Path) -> None:
    log = tmp_path / "daemon.log"
    _write_log(
        log,
        _routing_line(session_id=_SESSION, generation_id=_GEN_C, model_id=_MODEL_C),
        _routing_line(session_id=_SESSION, generation_id=_GEN_B, model_id=_MODEL_B),
    )
    out = confirm_routed_model(
        _SESSION,
        {"model": _MODEL_C},
        evaluate_js=_eval_returning(_GEN_C),
        baseline_request_id=_GEN_BASELINE,
        daemon_log=log,
    )
    assert out["step"] == "confirmed_match"
    assert out["observed"]["model_observed"]["slug"] == _MODEL_C
    assert out["evidence"]["routing"]["generation_id"] == _GEN_C


@pytest.mark.offline
def test_join_filters_on_conversation_id(tmp_path: Path) -> None:
    log = tmp_path / "daemon.log"
    _write_log(
        log,
        _routing_line(session_id=_SESSION, generation_id=_GEN_B, model_id=_MODEL_X),
        _routing_line(session_id=_OTHER_SESSION, generation_id=_GEN_B, model_id=_MODEL_Y),
    )
    out = confirm_routed_model(
        _SESSION,
        {"model": _MODEL_X},
        evaluate_js=_eval_returning(_GEN_B),
        baseline_request_id=_GEN_BASELINE,
        daemon_log=log,
    )
    assert out["step"] == "confirmed_match"
    assert out["observed"]["model_observed"]["slug"] == _MODEL_X


@pytest.mark.offline
def test_join_other_session_line_only_is_absent(tmp_path: Path) -> None:
    log = tmp_path / "daemon.log"
    _write_log(log, _routing_line(session_id=_OTHER_SESSION, generation_id=_GEN_B, model_id=_MODEL_X))
    out = confirm_routed_model(
        _SESSION,
        {"model": _MODEL_X},
        evaluate_js=_eval_returning(_GEN_B),
        baseline_request_id=_GEN_BASELINE,
        daemon_log=log,
    )
    assert out["step"] == "unconfirmed_id_absent"
    assert out["observed"]["model_confirmed"] == "unconfirmable"
    assert out["end_state"]["reached"] is False


@pytest.mark.offline
def test_join_takes_last_match_for_same_generation(tmp_path: Path) -> None:
    log = tmp_path / "daemon.log"
    _write_log(
        log,
        _routing_line(session_id=_SESSION, generation_id=_GEN_B, model_id=_MODEL_Y),
        _routing_line(session_id=_SESSION, generation_id=_GEN_B, model_id=_MODEL_X),
    )
    out = confirm_routed_model(
        _SESSION,
        {"model": _MODEL_X},
        evaluate_js=_eval_returning(_GEN_B),
        baseline_request_id=_GEN_BASELINE,
        daemon_log=log,
    )
    assert out["step"] == "confirmed_match"
    assert out["observed"]["model_observed"]["slug"] == _MODEL_X


@pytest.mark.offline
def test_duty_resolves_and_alias_echoes_key(tmp_path: Path) -> None:
    log = tmp_path / "daemon.log"
    _write_log(log, _routing_line(session_id=_SESSION, generation_id=_GEN_B, model_id=_MODEL_X))
    seen: list[str] = []

    def _resolver(key: str) -> dict[str, str]:
        seen.append(key)
        return {"slug": _MODEL_X}

    out = confirm_routed_model(
        _SESSION,
        {"duty": "hop.successor"},
        evaluate_js=_eval_returning(_GEN_B),
        baseline_request_id=_GEN_BASELINE,
        daemon_log=log,
        resolve_duty=_resolver,
    )
    assert seen == ["hop.successor"]
    assert out["step"] == "confirmed_match"
    assert out["observed"]["model_requested"] == {"alias": "hop.successor", "slug": _MODEL_X}
    assert out["observed"]["per_field"]["model"]["requested"] == _MODEL_X


@pytest.mark.offline
def test_duty_mismatch_compares_resolved_slug(tmp_path: Path) -> None:
    log = tmp_path / "daemon.log"
    _write_log(log, _routing_line(session_id=_SESSION, generation_id=_GEN_B, model_id=_MODEL_Y))
    out = confirm_routed_model(
        _SESSION,
        {"duty": "hop.successor"},
        evaluate_js=_eval_returning(_GEN_B),
        baseline_request_id=_GEN_BASELINE,
        daemon_log=log,
        resolve_duty=lambda _k: {"slug": _MODEL_X},
    )
    assert out["step"] == "confirmed_mismatch"
    assert out["ok"] is False
    assert out["observed"]["model_requested"] == {"alias": "hop.successor", "slug": _MODEL_X}
    assert out["observed"]["model_observed"]["slug"] == _MODEL_Y
