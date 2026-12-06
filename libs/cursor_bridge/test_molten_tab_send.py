"""Offline tests for molten-tab-send-v1 (``send_with_model``)."""

from __future__ import annotations

import json
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from cursor_bridge.molten_hop_model import validate_hop_model_effort
from cursor_bridge.molten_tab_probe import probe_routed_turn
from cursor_bridge.molten_tab_send import (
    _append_routing_line,
    send_with_model,
)

_SESSION = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
_GEN_OLD = "11111111-1111-1111-1111-111111111111"
_GEN_NEW = "22222222-2222-2222-2222-222222222222"
_MODEL_CATALOG = "grok-4.7-high-fast"
_MODEL_LOG = "grok-4.7"
_MSG = "Hello molten tab send probe"
_MSG_MID = "prefix body suffix needle territory"

_ROUTING_MARKER = (
    "@anysphere/agent-host:turn-routing: Selected Agent Host turn runtime"
)

_TOP_KEYS = frozenset(
    {"ok", "verb", "surface", "step", "requested", "observed", "end_state", "evidence"}
)
_END_STATE_KEYS = frozenset({"name", "reached", "elapsed_ms", "attempts"})
_EVIDENCE_BLOCK_KEYS = frozenset({"send", "catalog", "read_back", "error"})

_CATALOG: dict[str, Any] = {
    "models": [
        {
            "id": _MODEL_CATALOG,
            "knobs": {
                "effort": ["low", "high"],
                "fast": ["on", "off"],
            },
            "default_variant": {"effort": "high", "fast": "on"},
        },
        {
            "id": "grok-4.7",
            "knobs": {
                "effort": ["low", "high"],
                "fast": ["on", "off"],
            },
            "default_variant": {"effort": "high", "fast": "on"},
        },
        {
            "id": "composer-2.5-fast",
            "knobs": {},
            "default_variant": {},
        },
    ]
}


def _parse_send_args(expr: str) -> dict[str, Any]:
    marker = "const args = "
    start = expr.index(marker) + len(marker)
    obj, _end = json.JSONDecoder().raw_decode(expr, start)
    if not isinstance(obj, dict):
        raise AssertionError("args is not an object")
    return obj


def _ok_eval(
    *,
    message_id: str = "mid-1",
    log_path: Path | None = None,
    append: tuple[str, str, str] | None = None,
) -> Any:
    def _eval(_expr: str) -> dict[str, Any]:
        if log_path is not None and append is not None:
            sid, gen, model = append
            _append_routing_line(log_path, session_id=sid, generation_id=gen, model_id=model)
        return {
            "ok": True,
            "messageId": message_id,
            "transport": "interactions.send",
            "userTexts": [_MSG[:120]],
        }

    return _eval


def _preexisting_latest_log(path: Path) -> None:
    payload = json.dumps(
        {
            "conversationId": _SESSION,
            "generationUUID": _GEN_OLD,
            "modelId": _MODEL_LOG,
            "actionCase": "chat",
            "disposition": "routed",
            "reason": "model_selected",
            "runtime": "agent",
        },
        separators=(",", ":"),
    )
    path.write_text(f"{_ROUTING_MARKER} {payload}\n", encoding="utf-8")


def _turn_sent_via_log(tmp_path: Path) -> tuple[Path, Any]:
    log = tmp_path / "daemon.log"
    log.write_text("", encoding="utf-8")
    ev = _ok_eval(
        log_path=log,
        append=(_SESSION, _GEN_NEW, _MODEL_LOG),
    )
    return log, ev


@pytest.mark.parametrize(
    "kwargs,step,check",
    [
        (
            {"session_id": "", "text": _MSG, "model": _MODEL_CATALOG},
            "invalid_session_id",
            lambda ev: ev["evidence"]["send"] is None,
        ),
        (
            {"session_id": _SESSION, "text": 5, "model": _MODEL_CATALOG},
            "invalid_text",
            lambda ev: ev["evidence"]["send"] is None,
        ),
        (
            {"session_id": _SESSION, "text": "   ", "model": _MODEL_CATALOG},
            "empty_text",
            lambda ev: ev["evidence"]["send"] is None,
        ),
        (
            {"session_id": _SESSION, "text": _MSG, "model": ""},
            "invalid_model_id",
            lambda ev: ev["evidence"]["catalog"] is None,
        ),
        (
            {
                "session_id": _SESSION,
                "text": _MSG,
                "model": _MODEL_CATALOG,
                "catalog": "not-a-dict",
            },
            "catalog_unavailable",
            lambda ev: ev["evidence"]["catalog"]["error"] is not None,
        ),
        (
            {
                "session_id": _SESSION,
                "text": _MSG,
                "model": _MODEL_CATALOG,
                "catalog": {"models": "nope"},
            },
            "catalog_unavailable",
            lambda ev: ev["evidence"]["catalog"]["error"] is not None,
        ),
        (
            {
                "session_id": _SESSION,
                "text": _MSG,
                "model": _MODEL_CATALOG,
                "evaluate_js": "not-callable",
            },
            "send_evaluation_failed",
            lambda ev: ev["evidence"]["error"]["type"] == "TypeError",
        ),
        (
            {
                "session_id": _SESSION,
                "text": _MSG,
                "model": _MODEL_CATALOG,
                "read_back": "yes",
            },
            "turn_sent",
            lambda ev: ev["requested"]["read_back"] is False,
        ),
    ],
)
def test_input_outcomes_table(
    tmp_path: Path,
    kwargs: dict[str, Any],
    step: str,
    check: Any,
) -> None:
    log, ev = _turn_sent_via_log(tmp_path)
    base = {
        "evaluate_js": ev,
        "catalog": _CATALOG,
        "daemon_log": log,
        "read_back": False,
    }
    base.update(kwargs)
    out = send_with_model(**base)  # type: ignore[arg-type]
    assert out["step"] == step
    check(out)


def test_sends_with_resolved_model_dict(tmp_path: Path) -> None:
    captured: list[str] = []

    def _cap(expr: str) -> dict[str, Any]:
        captured.append(expr)
        return {"ok": True, "messageId": "m", "transport": "interactions.send"}

    out = send_with_model(
        _SESSION,
        _MSG,
        _MODEL_CATALOG,
        evaluate_js=_cap,
        catalog=_CATALOG,
        read_back=False,
    )
    assert out["step"] == "turn_sent"
    wire = validate_hop_model_effort(_MODEL_CATALOG, None, catalog=_CATALOG)
    args = _parse_send_args(captured[0])
    assert args["model"] == wire


def test_caller_message_id_is_used(tmp_path: Path) -> None:
    captured: list[str] = []

    def _cap(expr: str) -> dict[str, Any]:
        captured.append(expr)
        return {"ok": True, "messageId": "caller-id", "transport": "interactions.send"}

    send_with_model(
        _SESSION,
        _MSG,
        _MODEL_CATALOG,
        evaluate_js=_cap,
        catalog=_CATALOG,
        message_id="caller-id",
        read_back=False,
    )
    args = _parse_send_args(captured[0])
    assert args["messageId"] == "caller-id"


def test_absent_message_id_is_left_to_js_mint(tmp_path: Path) -> None:
    captured: list[str] = []

    def _cap(expr: str) -> dict[str, Any]:
        captured.append(expr)
        return {"ok": True, "messageId": "js-minted", "transport": "interactions.send"}

    send_with_model(
        _SESSION,
        _MSG,
        _MODEL_CATALOG,
        evaluate_js=_cap,
        catalog=_CATALOG,
        read_back=False,
    )
    args = _parse_send_args(captured[0])
    assert args["messageId"] is None


def test_empty_message_id_is_treated_as_none(tmp_path: Path) -> None:
    captured: list[str] = []

    def _cap(expr: str) -> dict[str, Any]:
        captured.append(expr)
        return {"ok": True, "messageId": "minted", "transport": "interactions.send"}

    out = send_with_model(
        _SESSION,
        _MSG,
        _MODEL_CATALOG,
        evaluate_js=_cap,
        catalog=_CATALOG,
        message_id="",
        read_back=False,
    )
    assert out["requested"]["message_id"] is None
    args = _parse_send_args(captured[0])
    assert args["messageId"] is None


def test_daemon_log_str_is_converted(tmp_path: Path) -> None:
    log, ev = _turn_sent_via_log(tmp_path)
    out = send_with_model(
        _SESSION,
        _MSG,
        _MODEL_CATALOG,
        evaluate_js=ev,
        catalog=_CATALOG,
        daemon_log=str(log),
    )
    assert out["step"] == "turn_sent"


def test_params_are_exactly_validator_defaults() -> None:
    captured: list[str] = []

    def _cap(expr: str) -> dict[str, Any]:
        captured.append(expr)
        return {"ok": True, "messageId": "m", "transport": "interactions.send"}

    wire = validate_hop_model_effort("grok-4.7", None, catalog=_CATALOG)
    send_with_model(
        _SESSION,
        _MSG,
        "grok-4.7",
        evaluate_js=_cap,
        catalog=_CATALOG,
        read_back=False,
    )
    args = _parse_send_args(captured[-1])
    assert args["model"] == wire
    top_keys = set(args.keys())
    for forbidden in ("effort", "fast", "reasoning", "thinking"):
        assert forbidden not in top_keys
    param_ids = {p["id"] for p in args["model"]["params"]}
    assert "reasoning_effort" in param_ids
    assert "effort" not in param_ids


@pytest.mark.parametrize(
    "reason",
    [
        "startup_shared",
        "no_link_bridges",
        "no_interactions_send",
        "no_conversation_open",
        "interactions_send_rejected",
    ],
)
def test_send_not_accepted_each_reason(reason: str) -> None:
    out = send_with_model(
        _SESSION,
        _MSG,
        _MODEL_CATALOG,
        evaluate_js=lambda _e: {"ok": False, "reason": reason},
        catalog=_CATALOG,
        read_back=False,
    )
    assert out["step"] == "send_not_accepted"
    assert out["observed"]["delivery"] == "not_sent"
    assert out["evidence"]["send"]["reason"] == reason


@pytest.mark.parametrize(
    "reason",
    ["conversation_open_rejected", "no_visible_user_turn"],
)
def test_sent_not_confirmed_each_reason(reason: str) -> None:
    out = send_with_model(
        _SESSION,
        _MSG,
        _MODEL_CATALOG,
        evaluate_js=lambda _e: {"ok": False, "reason": reason, "messageId": "m"},
        catalog=_CATALOG,
        read_back=False,
    )
    assert out["step"] == "sent_not_confirmed"
    assert out["observed"]["delivery"] == "sent_not_confirmed"
    assert out["end_state"]["reached"] is True


def test_unrecognised_reason_is_send_not_accepted_unknown_delivery() -> None:
    out = send_with_model(
        _SESSION,
        _MSG,
        _MODEL_CATALOG,
        evaluate_js=lambda _e: {"ok": False, "reason": "future_reason"},
        catalog=_CATALOG,
        read_back=False,
    )
    assert out["step"] == "send_not_accepted"
    assert out["observed"]["delivery"] == "unknown"


def test_evaluate_js_raising_custom_exception_is_send_evaluation_failed() -> None:
    class CustomError(Exception):
        pass

    def _boom(_e: str) -> dict[str, Any]:
        raise CustomError("eval broke")

    out = send_with_model(
        _SESSION,
        _MSG,
        _MODEL_CATALOG,
        evaluate_js=_boom,
        catalog=_CATALOG,
        read_back=False,
    )
    assert out["step"] == "send_evaluation_failed"
    assert out["evidence"]["error"]["type"] == "CustomError"
    assert out["observed"]["delivery"] == "unknown"


def test_delivery_field_per_step(tmp_path: Path) -> None:
    rows: list[tuple[dict[str, Any], str, bool, str, bool]] = []
    log, ev = _turn_sent_via_log(tmp_path)
    log_preexisting = tmp_path / "preexisting.log"
    _preexisting_latest_log(log_preexisting)
    rows.append(
        (
            {
                "session_id": _SESSION,
                "text": _MSG,
                "model": _MODEL_CATALOG,
                "evaluate_js": ev,
                "catalog": _CATALOG,
                "daemon_log": log,
            },
            "turn_sent",
            True,
            "sent_confirmed",
            True,
        )
    )
    rows.append(
        (
            {
                "session_id": _SESSION,
                "text": _MSG,
                "model": _MODEL_CATALOG,
                "evaluate_js": _ok_eval(),
                "catalog": _CATALOG,
                "daemon_log": log_preexisting,
            },
            "read_back_unavailable",
            True,
            "sent_confirmed",
            True,
        )
    )
    rows.append(
        (
            {
                "session_id": _SESSION,
                "text": _MSG,
                "model": _MODEL_CATALOG,
                "evaluate_js": lambda _e: {"ok": False, "reason": "no_visible_user_turn"},
                "catalog": _CATALOG,
                "read_back": False,
            },
            "sent_not_confirmed",
            False,
            "sent_not_confirmed",
            True,
        )
    )
    rows.append(
        (
            {
                "session_id": _SESSION,
                "text": _MSG,
                "model": _MODEL_CATALOG,
                "evaluate_js": lambda _e: {"ok": False, "reason": "no_link_bridges"},
                "catalog": _CATALOG,
                "read_back": False,
            },
            "send_not_accepted",
            False,
            "not_sent",
            False,
        )
    )
    rows.append(
        (
            {
                "session_id": _SESSION,
                "text": _MSG,
                "model": _MODEL_CATALOG,
                "evaluate_js": lambda _e: (_ for _ in ()).throw(RuntimeError()),
                "catalog": _CATALOG,
                "read_back": False,
            },
            "send_evaluation_failed",
            False,
            "unknown",
            False,
        )
    )
    rows.append(
        (
            {
                "session_id": "",
                "text": _MSG,
                "model": _MODEL_CATALOG,
                "evaluate_js": _ok_eval(),
                "catalog": _CATALOG,
                "read_back": False,
            },
            "invalid_session_id",
            False,
            "not_sent",
            False,
        )
    )
    for kwargs, step, ok, delivery, reached in rows:
        out = send_with_model(**kwargs)  # type: ignore[arg-type]
        assert out["step"] == step, out
        assert out["ok"] is ok
        assert out["observed"]["delivery"] == delivery
        assert out["end_state"]["reached"] is reached

    with patch(
        "cursor_bridge.molten_tab_send.fetch_cursor_catalog",
        side_effect=urllib.error.URLError("nope"),
    ):
        out = send_with_model(
            _SESSION,
            _MSG,
            _MODEL_CATALOG,
            evaluate_js=_ok_eval(),
            catalog=None,
            read_back=False,
        )
    assert out["step"] == "catalog_unavailable"
    assert out["observed"]["delivery"] == "not_sent"


def test_attempts_always_one(tmp_path: Path) -> None:
    log, ev = _turn_sent_via_log(tmp_path)
    out = send_with_model(
        _SESSION,
        _MSG,
        _MODEL_CATALOG,
        evaluate_js=ev,
        catalog=_CATALOG,
        daemon_log=log,
    )
    assert out["end_state"]["attempts"] == 1


def _assert_no_baseline_read_back_unavailable(out: dict[str, Any]) -> None:
    assert out["step"] == "read_back_unavailable"
    assert out["ok"] is True
    assert out["observed"]["delivery"] == "sent_confirmed"
    assert out["observed"]["routed_model"] is None
    assert out["observed"]["generation_id"] is None
    assert out["observed"]["match"] == "unknown"
    assert out["evidence"]["read_back"]["binding_basis"] == "no_baseline"
    assert out["evidence"]["read_back"]["reason"] == "no_baseline"


def test_no_baseline_unavailable_when_after_probe_reads_row(tmp_path: Path) -> None:
    import cursor_bridge.molten_tab_send as mod

    log, ev = _turn_sent_via_log(tmp_path)
    real_probe = mod.probe_routed_turn
    calls = {"n": 0}

    def _probe(*args: Any, **kwargs: Any) -> dict[str, Any]:
        calls["n"] += 1
        if calls["n"] == 1:
            return {
                "ok": False,
                "step": "daemon_log_missing",
                "observed": {},
                "evidence": {"daemon_log": None, "error": None},
            }
        return real_probe(*args, **kwargs)

    with patch.object(mod, "probe_routed_turn", side_effect=_probe):
        out = send_with_model(
            _SESSION,
            _MSG,
            _MODEL_CATALOG,
            evaluate_js=ev,
            catalog=_CATALOG,
            daemon_log=log,
        )
    _assert_no_baseline_read_back_unavailable(out)
    assert out["evidence"]["read_back"]["probe_step"] == "routed_turn_read"


def test_no_baseline_unavailable_when_after_probe_reads_no_row(
    tmp_path: Path,
) -> None:
    import cursor_bridge.molten_tab_send as mod

    log = tmp_path / "daemon.log"
    log.write_text("", encoding="utf-8")
    calls = {"n": 0}
    real_probe = mod.probe_routed_turn

    def _probe(*args: Any, **kwargs: Any) -> dict[str, Any]:
        calls["n"] += 1
        if calls["n"] == 1:
            return {
                "ok": False,
                "step": "daemon_log_missing",
                "observed": {},
                "evidence": {"daemon_log": None, "error": None},
            }
        return real_probe(*args, **kwargs)

    with patch.object(mod, "probe_routed_turn", side_effect=_probe):
        out = send_with_model(
            _SESSION,
            _MSG,
            _MODEL_CATALOG,
            evaluate_js=_ok_eval(),
            catalog=_CATALOG,
            daemon_log=log,
        )
    _assert_no_baseline_read_back_unavailable(out)
    assert out["evidence"]["read_back"]["probe_step"] == "no_routing_line"


def test_read_back_ignores_preexisting_latest_row(tmp_path: Path) -> None:
    fixture = tmp_path / "daemon.log"
    _preexisting_latest_log(fixture)
    out = send_with_model(
        _SESSION,
        _MSG,
        _MODEL_CATALOG,
        evaluate_js=_ok_eval(),
        catalog=_CATALOG,
        daemon_log=fixture,
    )
    assert out["step"] == "read_back_unavailable"
    assert out["evidence"]["read_back"]["reason"] == "no_new_routing_row"
    assert out["observed"]["match"] == "unknown"
    assert out["observed"]["routed_model"] is None
    assert out["observed"]["routed_model"] != _MODEL_LOG


def test_read_back_binds_new_row(tmp_path: Path) -> None:
    log, ev = _turn_sent_via_log(tmp_path)
    out = send_with_model(
        _SESSION,
        _MSG,
        _MODEL_CATALOG,
        evaluate_js=ev,
        catalog=_CATALOG,
        daemon_log=log,
    )
    assert out["step"] == "turn_sent"
    assert out["observed"]["generation_id"] == _GEN_NEW
    assert out["observed"]["match"] == "mismatch"


def test_match_when_routed_model_equals_requested(tmp_path: Path) -> None:
    log = tmp_path / "daemon.log"
    log.write_text("", encoding="utf-8")
    ev = _ok_eval(
        log_path=log,
        append=(_SESSION, _GEN_NEW, _MODEL_CATALOG),
    )
    out = send_with_model(
        _SESSION,
        _MSG,
        _MODEL_CATALOG,
        evaluate_js=ev,
        catalog=_CATALOG,
        daemon_log=log,
    )
    assert out["observed"]["match"] == "match"


def test_mismatch_is_reported_not_raised(tmp_path: Path) -> None:
    calls = {"eval": 0, "probe": 0}
    import cursor_bridge.molten_tab_send as mod

    log, base_ev = _turn_sent_via_log(tmp_path)
    real_probe = mod.probe_routed_turn

    def _counting_probe(*args: Any, **kwargs: Any) -> dict[str, Any]:
        calls["probe"] += 1
        return real_probe(*args, **kwargs)

    def _eval(expr: str) -> dict[str, Any]:
        calls["eval"] += 1
        return base_ev(expr)

    with patch.object(mod, "probe_routed_turn", side_effect=_counting_probe):
        out = send_with_model(
            _SESSION,
            _MSG,
            _MODEL_CATALOG,
            evaluate_js=_eval,
            catalog=_CATALOG,
            daemon_log=log,
        )
    assert out["ok"] is True
    assert out["step"] == "turn_sent"
    assert out["observed"]["match"] == "mismatch"
    assert calls["eval"] == 1
    assert calls["probe"] <= 2
    assert out["end_state"]["attempts"] == 1


def test_read_back_false_skips_probe(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import cursor_bridge.molten_tab_send as mod

    def _forbidden(*_a: Any, **_k: Any) -> dict[str, Any]:
        raise AssertionError("probe must not run")

    monkeypatch.setattr(mod, "probe_routed_turn", _forbidden)
    out = send_with_model(
        _SESSION,
        _MSG,
        _MODEL_CATALOG,
        evaluate_js=_ok_eval(),
        catalog=_CATALOG,
        read_back=False,
    )
    assert out["step"] == "turn_sent"
    assert out["evidence"]["read_back"] is None


def test_probe_non_ok_step_is_carried_in_evidence(tmp_path: Path) -> None:
    log = tmp_path / "daemon.log"
    log.write_text("noise only\n", encoding="utf-8")
    out = send_with_model(
        _SESSION,
        _MSG,
        _MODEL_CATALOG,
        evaluate_js=_ok_eval(
            log_path=log,
            append=(_SESSION, _GEN_NEW, _MODEL_LOG),
        ),
        catalog=_CATALOG,
        daemon_log=log,
    )
    assert out["step"] == "turn_sent"
    rb = out["evidence"]["read_back"]
    assert rb["probe_step"] == "routed_turn_read"
    assert rb["binding_basis"] in {"no_routing_line", "routed_turn_read"}


def test_exception_in_match_computation_keeps_turn_sent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import cursor_bridge.molten_tab_send as mod

    log, ev = _turn_sent_via_log(tmp_path)
    real = mod.probe_routed_turn

    def _probe(*args: Any, **kwargs: Any) -> dict[str, Any]:
        result = real(*args, **kwargs)
        if result.get("step") == "routed_turn_read":
            obs = dict(result["observed"])
            obs["model"] = _RaisingEq("grok")
            result = dict(result)
            result["observed"] = obs
        return result

    calls = {"eval": 0}

    def _eval(expr: str) -> dict[str, Any]:
        calls["eval"] += 1
        return ev(expr)

    with patch.object(mod, "probe_routed_turn", side_effect=_probe):
        out = send_with_model(
            _SESSION,
            _MSG,
            _MODEL_CATALOG,
            evaluate_js=_eval,
            catalog=_CATALOG,
            daemon_log=log,
        )
    assert out["ok"] is True
    assert out["step"] == "read_back_unavailable"
    assert out["observed"]["match"] == "unknown"
    assert calls["eval"] == 1


class _RaisingEq(str):
    def __eq__(self, other: object) -> bool:
        raise RuntimeError("eq broke")

    __hash__ = str.__hash__


def test_invalid_model_id_lists_allowed_ids() -> None:
    out = send_with_model(
        _SESSION,
        _MSG,
        "not-in-catalog",
        evaluate_js=_ok_eval(),
        catalog=_CATALOG,
        read_back=False,
    )
    assert out["step"] == "invalid_model_id"
    allowed = out["evidence"]["catalog"]["allowed_ids"]
    assert "composer-2.5-fast" in allowed


def _catalog_fetch_urlerror(**_: Any) -> Any:
    raise urllib.error.URLError("net")


def _catalog_fetch_json_list(**_: Any) -> Any:
    return json.loads("[]")


def _catalog_fetch_bad_models(**_: Any) -> Any:
    return {"models": "not-a-list"}


@pytest.mark.parametrize(
    "fetch_fn",
    [
        _catalog_fetch_urlerror,
        _catalog_fetch_json_list,
        _catalog_fetch_bad_models,
    ],
)
def test_catalog_unavailable_cases(
    fetch_fn: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    import cursor_bridge.molten_tab_send as mod

    monkeypatch.setattr(mod, "fetch_cursor_catalog", fetch_fn)
    out = send_with_model(
        _SESSION,
        _MSG,
        _MODEL_CATALOG,
        evaluate_js=_ok_eval(),
        catalog=None,
        read_back=False,
    )
    assert out["step"] == "catalog_unavailable"


def test_injected_catalog_makes_no_network_call(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        urllib.request,
        "urlopen",
        lambda *_a, **_k: (_ for _ in ()).throw(AssertionError("urlopen")),
    )
    monkeypatch.setattr(
        "cursor_bridge.molten_hop_model.fetch_cursor_catalog",
        lambda **_: (_ for _ in ()).throw(AssertionError("fetch")),
    )
    out = send_with_model(
        _SESSION,
        _MSG,
        _MODEL_CATALOG,
        evaluate_js=_ok_eval(),
        catalog=_CATALOG,
        read_back=False,
    )
    assert out["step"] == "turn_sent"


@pytest.mark.parametrize(
    "case",
    [
        "model_strip_raises",
        "catalog_not_dict",
        "catalog_get_raises",
        "eval_str_raises",
        "js_get_raises",
    ],
)
def test_never_raises_hostile_inputs(case: str) -> None:
    class StripRaises(str):
        def strip(self) -> str:
            raise RuntimeError("strip broke")

    class GetRaises(dict):
        def get(self, key: str, default: Any = None) -> Any:
            raise RuntimeError("get broke")

    class StrRaises(Exception):
        def __str__(self) -> str:
            raise RuntimeError("str broke")

    class JsGetRaises(dict):
        def get(self, key: str, default: Any = None) -> Any:
            raise RuntimeError("js get broke")

    if case == "model_strip_raises":
        out = send_with_model(
            _SESSION,
            _MSG,
            StripRaises(_MODEL_CATALOG),
            evaluate_js=_ok_eval(),
            catalog=_CATALOG,
            read_back=False,
        )
        assert out["step"] == "invalid_model_id"
    elif case == "catalog_not_dict":
        out = send_with_model(
            _SESSION,
            _MSG,
            _MODEL_CATALOG,
            evaluate_js=_ok_eval(),
            catalog=[],
            read_back=False,
        )
        assert out["step"] == "catalog_unavailable"
    elif case == "catalog_get_raises":
        out = send_with_model(
            _SESSION,
            _MSG,
            _MODEL_CATALOG,
            evaluate_js=_ok_eval(),
            catalog=GetRaises(models=[]),
            read_back=False,
        )
        assert out["step"] == "catalog_unavailable"
    elif case == "eval_str_raises":

        def _eval(_e: str) -> dict[str, Any]:
            raise StrRaises("x")

        out = send_with_model(
            _SESSION,
            _MSG,
            _MODEL_CATALOG,
            evaluate_js=_eval,
            catalog=_CATALOG,
            read_back=False,
        )
        assert out["step"] == "send_evaluation_failed"
    else:

        def _eval(_e: str) -> dict[str, Any]:
            return JsGetRaises(ok=True)

        out = send_with_model(
            _SESSION,
            _MSG,
            _MODEL_CATALOG,
            evaluate_js=_eval,
            catalog=_CATALOG,
            read_back=False,
        )
        assert out["step"] == "send_evaluation_failed"


def test_internal_error_after_send_reports_delivery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import cursor_bridge.molten_tab_send as mod

    log, ev = _turn_sent_via_log(tmp_path)

    calls = {"n": 0}
    real_probe = mod.probe_routed_turn

    def _boom(*args: Any, **kwargs: Any) -> dict[str, Any]:
        calls["n"] += 1
        if calls["n"] == 1:
            return real_probe(*args, **kwargs)
        raise RuntimeError("probe died")

    monkeypatch.setattr(mod, "probe_routed_turn", _boom)
    out = send_with_model(
        _SESSION,
        _MSG,
        _MODEL_CATALOG,
        evaluate_js=ev,
        catalog=_CATALOG,
        daemon_log=log,
    )
    assert out["step"] == "read_back_unavailable"
    assert out["observed"]["delivery"] == "sent_confirmed"
    assert out["evidence"]["read_back"]["reason"] == "internal_error"


def test_envelope_keys(tmp_path: Path) -> None:
    log, ev = _turn_sent_via_log(tmp_path)
    samples = [
        send_with_model(
            _SESSION,
            _MSG,
            _MODEL_CATALOG,
            evaluate_js=ev,
            catalog=_CATALOG,
            daemon_log=log,
        ),
        send_with_model("", _MSG, _MODEL_CATALOG, evaluate_js=ev, catalog=_CATALOG),
        send_with_model(
            _SESSION,
            _MSG,
            "missing",
            evaluate_js=ev,
            catalog=_CATALOG,
            read_back=False,
        ),
    ]
    probe_ok = probe_routed_turn(
        _SESSION,
        {"latest": True},
        daemon_log=log,
    )
    assert set(probe_ok.keys()) <= _TOP_KEYS
    for sample in samples:
        assert set(sample.keys()) == _TOP_KEYS
        assert set(sample["end_state"].keys()) == _END_STATE_KEYS
        assert set(sample["evidence"].keys()) == _EVIDENCE_BLOCK_KEYS


def test_no_message_text_in_any_envelope(tmp_path: Path) -> None:
    secret = "UniqueSecretPayloadXYZ"
    mid_secret = "mid" + secret + "tail"
    needle = mid_secret[:80]
    prefix = mid_secret[:120]

    def _eval(_e: str) -> dict[str, Any]:
        return {
            "ok": True,
            "messageId": "m",
            "transport": "interactions.send",
            "userTexts": [mid_secret],
            "sent": {"body": mid_secret},
            "detail": f"failed because {mid_secret} and expr",
        }

    log, append_ev = _turn_sent_via_log(tmp_path)

    def _assert_no_secret(envelope: dict[str, Any]) -> None:
        blob = json.dumps(envelope)
        assert mid_secret not in blob
        assert secret not in blob
        window = mid_secret[10:30]
        assert window not in blob or len(window) < 20

    cases: list[dict[str, Any]] = []
    cases.append(
        send_with_model(
            _SESSION,
            mid_secret,
            _MODEL_CATALOG,
            evaluate_js=append_ev,
            catalog=_CATALOG,
            daemon_log=log,
        )
    )
    cases.append(
        send_with_model(
            _SESSION,
            mid_secret,
            _MODEL_CATALOG,
            evaluate_js=lambda _e: {
                "ok": False,
                "reason": "no_visible_user_turn",
                "detail": mid_secret,
            },
            catalog=_CATALOG,
            read_back=False,
        )
    )
    cases.append(
        send_with_model(
            _SESSION,
            mid_secret,
            _MODEL_CATALOG,
            evaluate_js=lambda _e: {
                "ok": False,
                "reason": "no_link_bridges",
                "detail": mid_secret,
            },
            catalog=_CATALOG,
            read_back=False,
        )
    )

    def _eval_fail(_e: str) -> dict[str, Any]:
        raise ValueError(f"carry {mid_secret}")

    cases.append(
        send_with_model(
            _SESSION,
            mid_secret,
            _MODEL_CATALOG,
            evaluate_js=_eval_fail,
            catalog=_CATALOG,
            read_back=False,
        )
    )

    pre_log = tmp_path / "preexisting_rb.log"
    _preexisting_latest_log(pre_log)
    cases.append(
        send_with_model(
            _SESSION,
            mid_secret,
            _MODEL_CATALOG,
            evaluate_js=_ok_eval(),
            catalog=_CATALOG,
            daemon_log=pre_log,
        )
    )

    import cursor_bridge.molten_tab_send as mod

    probe_calls = {"n": 0}
    real_probe = mod.probe_routed_turn

    def _probe_fail(*args: Any, **kwargs: Any) -> dict[str, Any]:
        probe_calls["n"] += 1
        if probe_calls["n"] == 1:
            return real_probe(*args, **kwargs)
        raise RuntimeError(mid_secret)

    with patch.object(mod, "probe_routed_turn", side_effect=_probe_fail):
        cases.append(
            send_with_model(
                _SESSION,
                mid_secret,
                _MODEL_CATALOG,
                evaluate_js=append_ev,
                catalog=_CATALOG,
                daemon_log=log,
            )
        )

    for envelope in cases:
        _assert_no_secret(envelope)

    assert cases[0]["step"] == "turn_sent"
    assert cases[-1]["step"] == "read_back_unavailable"
    assert cases[-1]["evidence"]["read_back"]["reason"] == "internal_error"
    assert needle not in json.dumps(cases[1])
    assert prefix not in json.dumps(cases[2]) or "sha256" in json.dumps(cases[2])


def test_non_ok_envelopes_json_serializable(tmp_path: Path) -> None:
    log = tmp_path / "daemon.log"
    samples = [
        send_with_model("", _MSG, _MODEL_CATALOG, evaluate_js=_ok_eval(), catalog=_CATALOG),
        send_with_model(
            _SESSION,
            _MSG,
            _MODEL_CATALOG,
            evaluate_js=lambda _e: {"ok": False, "reason": "startup_shared"},
            catalog=_CATALOG,
            read_back=False,
        ),
        send_with_model(
            _SESSION,
            _MSG,
            "missing",
            evaluate_js=_ok_eval(),
            catalog=_CATALOG,
            read_back=False,
        ),
    ]
    for sample in samples:
        json.dumps(sample)


def test_no_effort_or_fast_parameter() -> None:
    import inspect

    sig = inspect.signature(send_with_model)
    assert "effort" not in sig.parameters
    assert "fast" not in sig.parameters


def test_verb_and_surface() -> None:
    out = send_with_model(
        _SESSION,
        _MSG,
        _MODEL_CATALOG,
        evaluate_js=_ok_eval(),
        catalog=_CATALOG,
        read_back=False,
    )
    assert out["verb"] == "molten-tab-send-v1"
    assert out["surface"] == "molten.tab"


def test_lone_surrogate_text_landed_send_stays_ok() -> None:
    out = send_with_model(
        _SESSION,
        "hi \ud800 there",
        _MODEL_CATALOG,
        evaluate_js=_ok_eval(),
        catalog=_CATALOG,
        read_back=False,
    )
    assert out["ok"] is True
    assert out["step"] == "turn_sent"
    assert out["observed"]["delivery"] == "sent_confirmed"


def test_failure_after_ok_true_before_read_back_stays_ok(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import cursor_bridge.molten_tab_send as mod

    def _boom(*_a: Any, **_k: Any) -> dict[str, Any]:
        raise RuntimeError("evidence build broke")

    calls = {"eval": 0}
    base = _ok_eval()

    def _eval(expr: str) -> dict[str, Any]:
        calls["eval"] += 1
        return base(expr)

    monkeypatch.setattr(mod, "_send_evidence_from_js", _boom)
    out = send_with_model(
        _SESSION,
        _MSG,
        _MODEL_CATALOG,
        evaluate_js=_eval,
        catalog=_CATALOG,
        read_back=False,
    )
    assert out["ok"] is True
    assert out["step"] == "read_back_unavailable"
    assert out["observed"]["delivery"] == "sent_confirmed"
    assert out["evidence"]["read_back"]["reason"] == "internal_error"
    assert calls["eval"] == 1


def test_js_ok_true_late_get_raises_stays_ok() -> None:
    class JsOkThenGetRaises(dict):
        def get(self, key: str, default: Any = None) -> Any:
            if key == "ok":
                return True
            raise RuntimeError("js get broke")

    def _eval(_e: str) -> dict[str, Any]:
        return JsOkThenGetRaises(ok=True)

    out = send_with_model(
        _SESSION,
        _MSG,
        _MODEL_CATALOG,
        evaluate_js=_eval,
        catalog=_CATALOG,
        read_back=False,
    )
    assert out["ok"] is True
    assert out["observed"]["delivery"] == "sent_confirmed"
    assert out["step"] == "read_back_unavailable"
    assert out["evidence"]["read_back"]["reason"] == "internal_error"


def test_pre_send_internal_error_reports_not_sent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import cursor_bridge.molten_tab_send as mod

    def _boom(*_a: Any, **_k: Any) -> str:
        raise RuntimeError("expression build broke")

    monkeypatch.setattr(mod, "interactions_send_expression", _boom)
    out = send_with_model(
        _SESSION,
        _MSG,
        _MODEL_CATALOG,
        evaluate_js=_ok_eval(),
        catalog=_CATALOG,
        read_back=False,
    )
    assert out["ok"] is False
    assert out["step"] == "internal_error"
    assert out["observed"]["delivery"] == "not_sent"


@pytest.mark.parametrize("as_dict", [True, False])
def test_escaped_message_text_is_redacted(as_dict: bool) -> None:
    text = 'line1\nz\u00fcrich "quoted" tail'
    detail: Any = {"err": text} if as_dict else f"Error: {text!r}"
    out = send_with_model(
        _SESSION,
        text,
        _MODEL_CATALOG,
        evaluate_js=lambda _e: {
            "ok": False,
            "reason": "interactions_send_rejected",
            "detail": detail,
        },
        catalog=_CATALOG,
        read_back=False,
    )
    blob = json.dumps(out)
    for form in (
        text,
        json.dumps(text)[1:-1],
        json.dumps(text, ensure_ascii=False)[1:-1],
        repr(text)[1:-1],
        "quoted",
    ):
        assert form not in blob
        assert form not in str(out["evidence"]["send"]["detail"])


def test_read_back_binds_new_row_over_existing_baseline(tmp_path: Path) -> None:
    log = tmp_path / "daemon.log"
    _preexisting_latest_log(log)
    ev = _ok_eval(log_path=log, append=(_SESSION, _GEN_NEW, _MODEL_CATALOG))
    out = send_with_model(
        _SESSION,
        _MSG,
        _MODEL_CATALOG,
        evaluate_js=ev,
        catalog=_CATALOG,
        daemon_log=log,
    )
    assert out["step"] == "turn_sent"
    assert out["observed"]["generation_id"] == _GEN_NEW
    assert out["observed"]["routed_model"] == _MODEL_CATALOG
    assert out["observed"]["match"] == "match"
    rb = out["evidence"]["read_back"]
    assert rb["binding_basis"] == "routed_turn_read"
    assert rb["baseline_generation_id"] == _GEN_OLD


def test_read_back_exception_records_error_and_basis(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import cursor_bridge.molten_tab_send as mod

    log = tmp_path / "daemon.log"
    _preexisting_latest_log(log)
    real_probe = mod.probe_routed_turn
    calls = {"n": 0}

    def _probe(*args: Any, **kwargs: Any) -> dict[str, Any]:
        calls["n"] += 1
        if calls["n"] == 1:
            return real_probe(*args, **kwargs)
        raise RuntimeError("probe died")

    monkeypatch.setattr(mod, "probe_routed_turn", _probe)
    out = send_with_model(
        _SESSION,
        _MSG,
        _MODEL_CATALOG,
        evaluate_js=_ok_eval(),
        catalog=_CATALOG,
        daemon_log=log,
    )
    assert out["ok"] is True
    assert out["step"] == "read_back_unavailable"
    rb = out["evidence"]["read_back"]
    assert rb["reason"] == "internal_error"
    assert rb["error"]["type"] == "RuntimeError"
    assert rb["binding_basis"] == "routed_turn_read"
    assert rb["baseline_generation_id"] == _GEN_OLD
    json.dumps(out)
