"""Unit tests for cursor-sdk stdio MCP contract filter (G5)."""

from __future__ import annotations

import ast
import io
import json
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))

from implement_admission.conductor_descent import (  # noqa: E402
    CONDUCTOR_DESCENDED_MANAGE_REASON,
    LineageView,
)

from scripts.mcp_bridge_contract_filter import (  # noqa: E402
    FILTERED_CONTRACTS,
    ULG_MCP_CONTRACT_ENV,
    _copy_downstream,
    filter_tools_list_payload,
    ledger_dispatch_holder_lookup,
    read_framed_message,
    refuse_conductor_descended_manage,
    should_filter_stdio,
    stamp_resume_caller_dispatch_id,
    stamp_team_dispatch_claim_defaults,
    write_framed_message,
)

TOOLS_LIST_FIXTURE = {
    "jsonrpc": "2.0",
    "id": 1,
    "result": {
        "tools": [
            {"name": "cortex", "description": "cortex"},
            {"name": "team_dispatch", "description": "dispatch"},
            {"name": "project_ask", "description": "ask"},
            {"name": "fs", "description": "fs"},
        ]
    },
}


def test_should_filter_stdio_unset_is_false() -> None:
    assert not should_filter_stdio({})


@pytest.mark.parametrize("contract", sorted(FILTERED_CONTRACTS))
def test_should_filter_stdio_for_implement_contracts(contract: str) -> None:
    assert should_filter_stdio({ULG_MCP_CONTRACT_ENV: contract})


def test_filter_tools_list_payload_trims_hidden_names() -> None:
    allow = frozenset({"cortex", "fs"})
    filtered = filter_tools_list_payload(TOOLS_LIST_FIXTURE, allow)
    names = {t["name"] for t in filtered["result"]["tools"]}
    assert names == allow
    assert "team_dispatch" not in names
    assert "project_ask" not in names


def test_filter_tools_list_payload_passthrough_non_tools_response() -> None:
    payload = {"jsonrpc": "2.0", "id": 2, "result": {"ok": True}}
    assert filter_tools_list_payload(payload, frozenset({"cortex"})) == payload


def test_framing_roundtrip() -> None:
    payload = {"jsonrpc": "2.0", "method": "tools/list", "id": 3}
    buf = io.BytesIO()
    write_framed_message(buf, payload)
    buf.seek(0)
    assert read_framed_message(buf) == payload


def test_default_mcp_url_matches_ide_vortex_code() -> None:
    """Breaks when SDK bridge default diverges from IDE vortex-code URL."""
    bridge_path = REPO_ROOT / "scripts" / "mcp-fastmcp-remote-bridge.py"
    source = bridge_path.read_text(encoding="utf-8")
    tree = ast.parse(source)
    for node in tree.body:
        if not isinstance(node, ast.Assign):
            continue
        for target in node.targets:
            if isinstance(target, ast.Name) and target.id == "DEFAULT_MCP_URL":
                assert isinstance(node.value, ast.Constant)
                assert node.value.value == "https://mcp.askapharmd.me/mcp/code"
                return
    pytest.fail("DEFAULT_MCP_URL assignment not found")


def test_bridge_main_always_proxies_no_execve() -> None:
    bridge_path = REPO_ROOT / "scripts" / "mcp-fastmcp-remote-bridge.py"
    source = bridge_path.read_text(encoding="utf-8")
    tree = ast.parse(source)
    execve_calls = [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "execve"
    ]
    assert not execve_calls, "execve path removed — all contracts must proxy"
    main_fn = next(
        node
        for node in tree.body
        if isinstance(node, ast.FunctionDef) and node.name == "main"
    )
    main_src = ast.get_source_segment(source, main_fn) or ""
    assert "should_filter_stdio" in main_src
    assert "run_filtered_stdio_proxy" in main_src


def test_filter_fixture_json_serializable() -> None:
    json.dumps(TOOLS_LIST_FIXTURE)


def _tools_call(arguments: dict) -> dict:
    return {
        "jsonrpc": "2.0",
        "id": 4,
        "method": "tools/call",
        "params": {"name": "team_dispatch", "arguments": arguments},
    }


def _drive_downstream(
    message: dict,
    *,
    review_gate: bool,
    seat_thread: str | None = None,
    conductor_dispatch_id: str = "",
) -> tuple[dict | None, dict | None]:
    client_in = io.BytesIO()
    write_framed_message(client_in, message)
    client_in.seek(0)
    child_in = io.BytesIO()
    client_out = io.BytesIO()
    _copy_downstream(
        child_in,
        client_in,
        pending_methods={},
        review_gate=review_gate,
        allow=frozenset({"team_dispatch", "cortex"}) if review_gate else None,
        seat_thread=seat_thread,
        client_out=client_out,
        conductor_dispatch_id=conductor_dispatch_id,
    )
    child_in.seek(0)
    client_out.seek(0)
    forwarded = read_framed_message(child_in)
    refused = read_framed_message(client_out)
    return forwarded, refused


_REVIEW_ARGS = {
    "op": "generate",
    "model": "cdp/opus-5",
    "purpose": "review",
    "contract": "freeform",
    "prompt": "diff",
    "dispatch_thread_id": "1",
}


def test_nested_filter_forwards_review_and_refuses_implement_spawn() -> None:
    forwarded, refused = _drive_downstream(
        _tools_call(_REVIEW_ARGS), review_gate=True, seat_thread="1"
    )
    assert forwarded == _tools_call(_REVIEW_ARGS)
    assert refused is None
    forwarded, refused = _drive_downstream(_tools_call(_REVIEW_ARGS), review_gate=True)
    assert forwarded is None
    assert refused is not None
    assert refused["error"]["code"] == -32602
    spawn = {
        "op": "generate",
        "seat": "cursor-sdk",
        "contract": "implement",
        "model": "cursor/composer-2.5",
        "dispatch_thread_id": "1",
    }
    forwarded, refused = _drive_downstream(
        _tools_call(spawn), review_gate=True, seat_thread="1"
    )
    assert forwarded is None
    assert refused is not None
    assert refused["error"]["code"] == -32602


def test_nested_filter_binds_thread_and_refuses_contract_none() -> None:
    forwarded, refused = _drive_downstream(
        _tools_call(_REVIEW_ARGS), review_gate=True, seat_thread="1"
    )
    assert forwarded == _tools_call(_REVIEW_ARGS) and refused is None
    for bad in (
        {**_REVIEW_ARGS, "contract": "none"},
        {**_REVIEW_ARGS, "dispatch_thread_id": "2"},
        {**_REVIEW_ARGS, "parent_thread": "2"},
    ):
        forwarded, refused = _drive_downstream(
            _tools_call(bad), review_gate=True, seat_thread="1"
        )
        assert forwarded is None
        assert refused["error"]["code"] == -32602


def test_nested_filter_refuses_panel_dispatch_by_name() -> None:
    message = {
        "jsonrpc": "2.0",
        "id": 9,
        "method": "tools/call",
        "params": {"name": "panel_dispatch", "arguments": {"op": "generate"}},
    }
    forwarded, refused = _drive_downstream(message, review_gate=True)
    assert forwarded is None
    assert refused is not None
    assert "panel_dispatch" in refused["error"]["message"]


def test_filtered_non_team_dispatch_forwards_without_seat_thread() -> None:
    cortex = {
        "jsonrpc": "2.0",
        "id": 11,
        "method": "tools/call",
        "params": {"name": "cortex", "arguments": {"tool": "entity_get"}},
    }
    forwarded, refused = _drive_downstream(cortex, review_gate=True, seat_thread=None)
    assert forwarded == cortex
    assert refused is None
    tools_list = {"jsonrpc": "2.0", "id": 12, "method": "tools/list", "params": {}}
    forwarded, refused = _drive_downstream(
        tools_list, review_gate=True, seat_thread=None
    )
    assert forwarded == tools_list
    assert refused is None


def _manage_call(action: str, *, force: bool = False) -> dict:
    arguments: dict = {"action": action, "service": "mcp"}
    if force:
        arguments["force"] = True
    return {
        "jsonrpc": "2.0",
        "id": 21,
        "method": "tools/call",
        "params": {"name": "manage", "arguments": arguments},
    }


def _drive_manage(message: dict, *, dispatch_id: str, rows: dict) -> tuple:
    client_in = io.BytesIO()
    write_framed_message(client_in, message)
    client_in.seek(0)
    child_in = io.BytesIO()
    client_out = io.BytesIO()
    _copy_downstream(
        child_in,
        client_in,
        pending_methods={},
        review_gate=False,
        client_out=client_out,
        conductor_dispatch_id=dispatch_id,
        conductor_lookup=lambda dispatch: rows.get(dispatch),
    )
    child_in.seek(0)
    client_out.seek(0)
    return read_framed_message(child_in), read_framed_message(client_out)


def test_bridge_refuses_conductor_manage_without_forwarding_omitted_arg() -> None:
    """Breaks when the seat omits caller_dispatch_id and the call still forwards."""
    rows = {
        "leaf": LineageView(contract="implement", nest_under="cond"),
        "cond": LineageView(contract="conductor"),
    }
    message = _manage_call("sync_restart", force=True)
    assert "caller_dispatch_id" not in message["params"]["arguments"]
    forwarded, refused = _drive_manage(message, dispatch_id="leaf", rows=rows)
    assert forwarded is None
    assert refused["error"]["data"]["reason"] == CONDUCTOR_DESCENDED_MANAGE_REASON


def test_bridge_refuses_recycle_giw_and_cancel_restart_intent() -> None:
    """A deny-list of restart verbs lets recycle_giw through. Allow-list refuses it."""
    rows = {"cond": LineageView(contract="conductor")}
    for action in ("recycle_giw", "cancel_restart_intent"):
        message = _manage_call(action)
        forwarded, refused = _drive_manage(message, dispatch_id="cond", rows=rows)
        assert forwarded is None
        assert refused["error"]["data"]["reason"] == CONDUCTOR_DESCENDED_MANAGE_REASON


def test_bridge_real_ledger_lookup_refuses_conductor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Production lookup, not a stub. Breaks when the ledger import fails open."""
    import sqlite3

    db = tmp_path / "dispatch.db"
    conn = sqlite3.connect(db)
    conn.execute(
        "CREATE TABLE cursor_sdk_dispatches ("
        "dispatch_id TEXT, contract TEXT, nest_under TEXT, "
        "hop_from TEXT, resume_of TEXT)"
    )
    conn.execute(
        "INSERT INTO cursor_sdk_dispatches VALUES (?, ?, NULL, NULL, NULL)",
        ("cond-real", "conductor"),
    )
    conn.commit()
    conn.close()
    monkeypatch.setenv("CURSOR_SDK_DISPATCH_LEDGER", str(db))
    refused = refuse_conductor_descended_manage(
        _manage_call("sync_restart"),
        dispatch_id="cond-real",
        lookup=None,
    )
    assert refused is None

    refused_force = refuse_conductor_descended_manage(
        _manage_call("sync_restart", force=True),
        dispatch_id="cond-real",
        lookup=None,
    )
    assert refused_force is not None
    assert (
        refused_force["error"]["data"]["reason"] == CONDUCTOR_DESCENDED_MANAGE_REASON
    )


def test_bridge_forwards_status_and_non_conductor_restart() -> None:
    rows = {"plain": LineageView(contract="implement")}
    status = _manage_call("status")
    forwarded, refused = _drive_manage(status, dispatch_id="plain", rows=rows)
    assert forwarded == status
    assert refused is None
    restart = _manage_call("sync_restart")
    forwarded, refused = _drive_manage(restart, dispatch_id="plain", rows=rows)
    assert forwarded == restart
    assert refused is None
    no_stamp = refuse_conductor_descended_manage(
        restart, dispatch_id="", lookup=lambda _i: rows["plain"]
    )
    assert no_stamp is None


def test_top_level_unfiltered_forwards_arbitrary_team_dispatch() -> None:
    """conductor handoff does not set ULG_MCP_CONTRACT, so the review gate is off."""
    assert not should_filter_stdio({ULG_MCP_CONTRACT_ENV: "conductor"})
    assert "conductor" not in FILTERED_CONTRACTS
    spawn = {
        "op": "generate",
        "seat": "cursor-sdk",
        "contract": "implement",
        "model": "cursor/composer-2.5",
    }
    forwarded, refused = _drive_downstream(_tools_call(spawn), review_gate=False)
    assert forwarded == _tools_call(spawn)
    assert refused is None


def test_bridge_stamps_caller_on_resume_of_generate_and_omits_to_thread(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Bridge stamp wins on resume_of generate; to_thread and empty stamp do not."""
    monkeypatch.setenv("ULG_STAMP_CALLER_DISPATCH_ID", "1")
    omitted = {
        "op": "generate",
        "seat": "cursor-sdk",
        "resume_of": "terminal-parent",
        "model": "cursor/composer-2.5",
    }
    forwarded, refused = _drive_downstream(
        _tools_call(omitted),
        review_gate=False,
        conductor_dispatch_id="holder-live",
    )
    assert refused is None
    assert forwarded is not None
    assert forwarded["params"]["arguments"]["caller_dispatch_id"] == "holder-live"
    assert forwarded["params"]["arguments"]["resume_of"] == "terminal-parent"

    overridden = dict(omitted)
    overridden["caller_dispatch_id"] = "other-seat"
    forwarded, refused = _drive_downstream(
        _tools_call(overridden),
        review_gate=False,
        conductor_dispatch_id="holder-live",
    )
    assert refused is None
    assert forwarded is not None
    assert forwarded["params"]["arguments"]["caller_dispatch_id"] == "holder-live"

    unchanged, refused = _drive_downstream(
        _tools_call(overridden), review_gate=False, conductor_dispatch_id=""
    )
    assert refused is None
    assert unchanged == _tools_call(overridden)

    to_thread = {
        "op": "to_thread",
        "seat": "cursor-sdk",
        "resume_of": "terminal-parent",
        "thread": "9",
    }
    forwarded, refused = _drive_downstream(
        _tools_call(to_thread),
        review_gate=False,
        conductor_dispatch_id="holder-live",
    )
    assert refused is None
    assert forwarded == _tools_call(to_thread)
    assert "caller_dispatch_id" not in forwarded["params"]["arguments"]

    bare = stamp_resume_caller_dispatch_id(
        _tools_call({"op": "generate", "seat": "cursor-sdk"}),
        dispatch_id="holder-live",
    )
    assert "caller_dispatch_id" not in bare["params"]["arguments"]


def test_bridge_stamps_claim_update_defaults_from_ledger(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ULG_STAMP_CALLER_DISPATCH_ID", "1")
    import sqlite3

    db = tmp_path / "dispatch.db"
    conn = sqlite3.connect(db)
    conn.execute(
        "CREATE TABLE cursor_sdk_dispatches (dispatch_id TEXT, caller_agent TEXT)"
    )
    conn.execute(
        "INSERT INTO cursor_sdk_dispatches VALUES (?, ?)",
        ("holder-live", "cursor"),
    )
    conn.commit()
    conn.close()
    monkeypatch.setenv("CURSOR_SDK_DISPATCH_LEDGER", str(db))
    stamped = stamp_team_dispatch_claim_defaults(
        _tools_call({"op": "claim_update", "work_status": "landed"}),
        dispatch_id="holder-live",
    )
    args = stamped["params"]["arguments"]
    assert args["claim_id"] == "holder-live"
    assert args["caller_dispatch_id"] == "holder-live"
    assert args["caller_agent"] == "cursor"

    explicit = stamp_team_dispatch_claim_defaults(
        _tools_call(
            {
                "op": "claim_release",
                "outcome": "completed",
                "claim_id": "other",
                "caller_agent": "web-claude",
            }
        ),
        dispatch_id="holder-live",
    )
    ex_args = explicit["params"]["arguments"]
    assert ex_args["claim_id"] == "other"
    assert ex_args["caller_dispatch_id"] == "holder-live"
    assert ex_args["caller_agent"] == "web-claude"

    partial = stamp_team_dispatch_claim_defaults(
        _tools_call({"op": "claim_release", "outcome": "failed"}),
        dispatch_id="holder-live",
    )
    part = partial["params"]["arguments"]
    assert part["caller_agent"] == "cursor"
    assert part["caller_dispatch_id"] == "holder-live"


def test_bridge_claim_defaults_explicit_house_claim_no_caller_agent_inject(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Explicit claim-<hash> must not receive bridge caller_agent injection."""
    monkeypatch.setenv("ULG_STAMP_CALLER_DISPATCH_ID", "1")
    house = stamp_team_dispatch_claim_defaults(
        _tools_call({"op": "claim_update", "claim_id": "claim-deadbeef", "work_status": "active"}),
        dispatch_id="holder-live",
    )
    args = house["params"]["arguments"]
    assert args["claim_id"] == "claim-deadbeef"
    assert args["caller_dispatch_id"] == "holder-live"
    assert "caller_agent" not in args


def test_bridge_claim_defaults_overwrites_model_caller_dispatch_id(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ULG_STAMP_CALLER_DISPATCH_ID", "1")
    stamped = stamp_team_dispatch_claim_defaults(
        _tools_call(
            {
                "op": "claim_update",
                "claim_id": "holder-live",
                "caller_dispatch_id": "model-wrong",
                "work_status": "landed",
            }
        ),
        dispatch_id="holder-live",
    )
    assert stamped["params"]["arguments"]["caller_dispatch_id"] == "holder-live"


def test_bridge_claim_defaults_whitespace_stamp_passthrough() -> None:
    raw = _tools_call({"op": "claim_update", "work_status": "landed"})
    assert (
        stamp_team_dispatch_claim_defaults(raw, dispatch_id="   ")["params"]["arguments"]
        == raw["params"]["arguments"]
    )


def test_bridge_claim_defaults_no_stamp_passthrough() -> None:
    raw = _tools_call({"op": "claim_update", "work_status": "landed"})
    assert (
        stamp_team_dispatch_claim_defaults(raw, dispatch_id="")["params"]["arguments"]
        == raw["params"]["arguments"]
    )


def test_stamp_off_hides_caller_dispatch_id_from_claim_ops(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("ULG_STAMP_CALLER_DISPATCH_ID", raising=False)
    stamped = stamp_team_dispatch_claim_defaults(
        _tools_call(
            {
                "op": "claim_update",
                "caller_dispatch_id": "model-wrong",
                "work_status": "landed",
            }
        ),
        dispatch_id="holder-live",
    )
    args = stamped["params"]["arguments"]
    assert args["claim_id"] == "holder-live"
    assert "caller_dispatch_id" not in args


def test_stamp_on_stamps_caller_dispatch_id_on_claim_ops(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ULG_STAMP_CALLER_DISPATCH_ID", "1")
    stamped = stamp_team_dispatch_claim_defaults(
        _tools_call({"op": "claim_update", "work_status": "active"}),
        dispatch_id="holder-live",
    )
    assert stamped["params"]["arguments"]["caller_dispatch_id"] == "holder-live"


def test_ledger_dispatch_holder_lookup_import_failure_returns_none(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import services.git_integration_worker.cursor_dispatch_ledger as ledger_mod

    def _boom() -> None:
        raise RuntimeError("ledger unavailable")

    monkeypatch.setattr(ledger_mod, "resolve_cursor_sdk_dispatch_ledger_path", _boom)
    stamped = stamp_team_dispatch_claim_defaults(
        _tools_call({"op": "claim_update", "work_status": "landed"}),
        dispatch_id="holder-live",
    )
    args = stamped["params"]["arguments"]
    assert args["claim_id"] == "holder-live"
    assert "caller_agent" not in args


def test_ledger_dispatch_holder_lookup_absent_row(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import sqlite3

    db = tmp_path / "empty.db"
    conn = sqlite3.connect(db)
    conn.execute(
        "CREATE TABLE cursor_sdk_dispatches (dispatch_id TEXT, caller_agent TEXT)"
    )
    conn.commit()
    conn.close()
    monkeypatch.setenv("CURSOR_SDK_DISPATCH_LEDGER", str(db))
    assert ledger_dispatch_holder_lookup("missing") is None


def test_stamp_off_hides_caller_dispatch_id_from_old_signature(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Unset stamp flag: resume_of generate never carries caller_dispatch_id.

    An MCP still on the old team_dispatch signature rejects that keyword
    (unexpected_keyword_argument / extra=forbid). The default-off bridge
    must forward resume_of without the field, including when the model
    supplied one, so the old receiver still accepts the call.
    """
    from pydantic import BaseModel, ConfigDict, ValidationError

    class _OldTeamDispatch(BaseModel):
        model_config = ConfigDict(extra="forbid")
        op: str
        seat: str | None = None
        resume_of: str | None = None
        model: str | None = None

    monkeypatch.delenv("ULG_STAMP_CALLER_DISPATCH_ID", raising=False)
    supplied = {
        "op": "generate",
        "seat": "cursor-sdk",
        "resume_of": "terminal-parent",
        "model": "cursor/composer-2.5",
        "caller_dispatch_id": "model-supplied",
    }
    forwarded, refused = _drive_downstream(
        _tools_call(supplied),
        review_gate=False,
        conductor_dispatch_id="holder-live",
    )
    assert refused is None
    assert forwarded is not None
    got = forwarded["params"]["arguments"]
    assert got["op"] == "generate"
    assert got["resume_of"] == "terminal-parent"
    assert "caller_dispatch_id" not in got
    _OldTeamDispatch.model_validate(got)
    with pytest.raises(ValidationError):
        _OldTeamDispatch.model_validate({**got, "caller_dispatch_id": "holder-live"})
