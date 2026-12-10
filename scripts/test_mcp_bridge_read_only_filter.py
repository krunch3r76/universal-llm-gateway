"""Read-only MCP middlebox gate tests (dispatch-read-only-mutation-prevention)."""

from __future__ import annotations

import io
import json
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))

from scripts.mcp_bridge_contract_filter import (  # noqa: E402
    READ_ONLY_MCP_TOOL_NAMES,
    ULG_MCP_READ_ONLY_ENV,
    _copy_downstream,
    filter_tools_list_payload,
    read_only_from_env,
    refuse_read_only_tools_call,
    should_filter_stdio,
    write_framed_message,
)

TOOLS_LIST_FIXTURE = {
    "jsonrpc": "2.0",
    "id": 1,
    "result": {
        "tools": [
            {"name": "fs"},
            {"name": "fs_read"},
            {"name": "team_dispatch"},
            {"name": "cortex"},
        ]
    },
}


def test_read_only_from_env_only_exact_one() -> None:
    assert not read_only_from_env({})
    assert not read_only_from_env({ULG_MCP_READ_ONLY_ENV: ""})
    assert not read_only_from_env({ULG_MCP_READ_ONLY_ENV: "0"})
    assert not read_only_from_env({ULG_MCP_READ_ONLY_ENV: "true"})
    assert read_only_from_env({ULG_MCP_READ_ONLY_ENV: "1"})


def test_should_filter_stdio_when_read_only() -> None:
    assert should_filter_stdio({ULG_MCP_READ_ONLY_ENV: "1"})


def test_bridge_read_only_trims_tools_list() -> None:
    filtered = filter_tools_list_payload(TOOLS_LIST_FIXTURE, READ_ONLY_MCP_TOOL_NAMES)
    names = {t["name"] for t in filtered["result"]["tools"]}
    assert names == {"fs_read", "team_dispatch"}


def _drive(
    message: dict,
    *,
    env: dict[str, str] | None = None,
) -> tuple[dict | None, bytes]:
    if env:
        import os

        prev = os.environ.get(ULG_MCP_READ_ONLY_ENV)
        os.environ[ULG_MCP_READ_ONLY_ENV] = env.get(ULG_MCP_READ_ONLY_ENV, "")
        try:
            return _drive_inner(message)
        finally:
            if prev is None:
                os.environ.pop(ULG_MCP_READ_ONLY_ENV, None)
            else:
                os.environ[ULG_MCP_READ_ONLY_ENV] = prev
    return _drive_inner(message)


def _drive_inner(message: dict) -> tuple[dict | None, bytes]:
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
        allow=READ_ONLY_MCP_TOOL_NAMES,
        client_out=client_out,
    )
    client_out.seek(0)
    refusal_line = client_out.readline()
    refusal = json.loads(refusal_line) if refusal_line.strip() else None
    return refusal, child_in.getvalue()


@pytest.mark.parametrize(
    "arguments,expect_refuse",
    [
        ({"name": "fs", "arguments": {"op": "write", "path": "cortex://x"}}, True),
        ({"name": "fs_read", "arguments": {"op": "read", "path": "cortex://x"}}, False),
        (
            {
                "name": "team_dispatch",
                "arguments": {"op": "generate", "seat": "cursor-sdk"},
            },
            True,
        ),
        (
            {"name": "team_dispatch", "arguments": {"op": "ledger"}},
            False,
        ),
        (
            {
                "name": "cortex_read",
                "arguments": {"tool": "activate", "arguments": "{}"},
            },
            True,
        ),
        (
            {
                "name": "cortex_read",
                "arguments": {"tool": "search", "arguments": "{}"},
            },
            False,
        ),
    ],
)
def test_bridge_read_only_refusal_matrix(arguments: dict, expect_refuse: bool) -> None:
    import os

    os.environ[ULG_MCP_READ_ONLY_ENV] = "1"
    try:
        refusal = refuse_read_only_tools_call(
            {
                "jsonrpc": "2.0",
                "id": 9,
                "method": "tools/call",
                "params": arguments,
            }
        )
        if expect_refuse:
            assert refusal is not None
            assert "read_only_dispatch_refused" in refusal["error"]["message"]
        else:
            assert refusal is None
    finally:
        os.environ.pop(ULG_MCP_READ_ONLY_ENV, None)


def test_bridge_read_only_refuses_fs_write_before_forwarding() -> None:
    import os

    os.environ[ULG_MCP_READ_ONLY_ENV] = "1"
    try:
        msg = {
            "jsonrpc": "2.0",
            "id": 10,
            "method": "tools/call",
            "params": {
                "name": "fs",
                "arguments": {"op": "write", "path": "cortex://notes/x"},
            },
        }
        refusal, child_bytes = _drive(msg)
        assert refusal is not None
        assert child_bytes == b""
    finally:
        os.environ.pop(ULG_MCP_READ_ONLY_ENV, None)


def test_bridge_read_only_allows_fs_read_and_ledger() -> None:
    import os

    os.environ[ULG_MCP_READ_ONLY_ENV] = "1"
    try:
        for params in (
            {"name": "fs_read", "arguments": {"op": "read", "path": "cortex://x"}},
            {"name": "team_dispatch", "arguments": {"op": "ledger"}},
            {
                "name": "cortex_read",
                "arguments": {"tool": "search", "arguments": "{}"},
            },
        ):
            refusal = refuse_read_only_tools_call(
                {
                    "jsonrpc": "2.0",
                    "id": 12,
                    "method": "tools/call",
                    "params": params,
                }
            )
            assert refusal is None
        refusal, child_bytes = _drive_inner(
            {
                "jsonrpc": "2.0",
                "id": 13,
                "method": "tools/call",
                "params": {
                    "name": "fs_read",
                    "arguments": {"op": "read", "path": "cortex://x"},
                },
            }
        )
        assert refusal is None
        assert child_bytes != b""
    finally:
        os.environ.pop(ULG_MCP_READ_ONLY_ENV, None)


@pytest.mark.parametrize(
    "params",
    [
        {"name": "grok_routing_read", "arguments": {}},
        {"name": "tool_search", "arguments": {"query": "x"}},
        {"name": "retrieve", "arguments": {}},
        {
            "name": "web_tab_read",
            "arguments": {"op": "status"},
        },
        {"name": "rag", "arguments": {"op": "search", "arguments": "{}"}},
        {"name": "team_dispatch", "arguments": {"op": "registry"}},
        {"name": "team_dispatch", "arguments": {"op": "occupancy"}},
    ],
)
def test_bridge_read_only_op_locator_per_allowed_tool(params: dict) -> None:
    import os

    os.environ[ULG_MCP_READ_ONLY_ENV] = "1"
    try:
        assert (
            refuse_read_only_tools_call(
                {
                    "jsonrpc": "2.0",
                    "id": 14,
                    "method": "tools/call",
                    "params": params,
                }
            )
            is None
        )
    finally:
        os.environ.pop(ULG_MCP_READ_ONLY_ENV, None)


def test_bridge_read_only_refuses_unknown_tool() -> None:
    import os

    os.environ[ULG_MCP_READ_ONLY_ENV] = "1"
    try:
        refusal = refuse_read_only_tools_call(
            {
                "jsonrpc": "2.0",
                "id": 15,
                "method": "tools/call",
                "params": {"name": "agent_bus", "arguments": {"tool": "send"}},
            }
        )
        assert refusal is not None
    finally:
        os.environ.pop(ULG_MCP_READ_ONLY_ENV, None)


def test_bridge_read_only_refuses_unparseable_arguments() -> None:
    import os

    os.environ[ULG_MCP_READ_ONLY_ENV] = "1"
    try:
        refusal = refuse_read_only_tools_call(
            {
                "jsonrpc": "2.0",
                "id": 16,
                "method": "tools/call",
                "params": {
                    "name": "cortex_read",
                    "arguments": "not-json",
                },
            }
        )
        assert refusal is not None
    finally:
        os.environ.pop(ULG_MCP_READ_ONLY_ENV, None)


def test_bridge_read_only_tape_harvest_false_allowed() -> None:
    import os

    os.environ[ULG_MCP_READ_ONLY_ENV] = "1"
    try:
        refusal = refuse_read_only_tools_call(
            {
                "jsonrpc": "2.0",
                "id": 17,
                "method": "tools/call",
                "params": {
                    "name": "agent_bus_read",
                    "arguments": {
                        "tool": "tape",
                        "arguments": json.dumps({"harvest": False}),
                    },
                },
            }
        )
        assert refusal is None
        refusal_h = refuse_read_only_tools_call(
            {
                "jsonrpc": "2.0",
                "id": 18,
                "method": "tools/call",
                "params": {
                    "name": "agent_bus_read",
                    "arguments": {
                        "tool": "tape",
                        "arguments": json.dumps({"harvest": True}),
                    },
                },
            }
        )
        assert refusal_h is not None
    finally:
        os.environ.pop(ULG_MCP_READ_ONLY_ENV, None)


def test_copy_downstream_read_only_uses_child_env_not_os_environ() -> None:
    """Refusal must read child_env when os.environ lacks ULG_MCP_READ_ONLY."""
    import os

    prev = os.environ.get(ULG_MCP_READ_ONLY_ENV)
    os.environ.pop(ULG_MCP_READ_ONLY_ENV, None)
    msg = {
        "jsonrpc": "2.0",
        "id": 20,
        "method": "tools/call",
        "params": {
            "name": "fs",
            "arguments": {"op": "write", "path": "cortex://notes/x"},
        },
    }
    client_in = io.BytesIO()
    write_framed_message(client_in, msg)
    client_in.seek(0)
    child_in = io.BytesIO()
    client_out = io.BytesIO()
    child_env = {ULG_MCP_READ_ONLY_ENV: "1"}
    try:
        _copy_downstream(
            child_in,
            client_in,
            pending_methods={},
            review_gate=False,
            allow=READ_ONLY_MCP_TOOL_NAMES,
            client_out=client_out,
            child_env=child_env,
        )
        client_out.seek(0)
        refusal_line = client_out.readline()
        assert refusal_line.strip()
        refusal = json.loads(refusal_line)
        assert "read_only_dispatch_refused" in refusal["error"]["message"]
        assert child_in.getvalue() == b""
    finally:
        if prev is None:
            os.environ.pop(ULG_MCP_READ_ONLY_ENV, None)
        else:
            os.environ[ULG_MCP_READ_ONLY_ENV] = prev


def _load_bridge_module():
    import importlib.util

    path = REPO_ROOT / "scripts" / "mcp-fastmcp-remote-bridge.py"
    spec = importlib.util.spec_from_file_location("mcp_fastmcp_remote_bridge_test", path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_main_ulg_mcp_read_only_sets_allow_to_read_only_tool_names(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bridge = _load_bridge_module()
    captured: dict[str, object] = {}

    def _fake_proxy(
        *,
        child_cmd: str,
        child_args: list[str],
        child_env: dict[str, str],
        allow: frozenset[str] | None,
    ) -> int:
        captured["allow"] = allow
        return 0

    monkeypatch.setattr(bridge, "run_filtered_stdio_proxy", _fake_proxy)
    monkeypatch.setattr(bridge, "resolve_mcp_bridge", lambda _repo: "scripts/x.py")
    monkeypatch.setattr(bridge, "resolve_mcp_token", lambda **_k: ("tok", "test"))
    monkeypatch.setattr(bridge, "resolve_fastmcp_remote_cmd", lambda: "/bin/false")
    monkeypatch.setattr(bridge, "_emit_startup", lambda **_k: None)
    monkeypatch.setenv(ULG_MCP_READ_ONLY_ENV, "1")
    with pytest.raises(SystemExit) as exc:
        bridge.main()
    assert exc.value.code == 0
    assert captured["allow"] == READ_ONLY_MCP_TOOL_NAMES


def test_bridge_read_only_refuses_agent_bus_read_mark_read() -> None:
    import os

    os.environ[ULG_MCP_READ_ONLY_ENV] = "1"
    for mark_read in (True, "true", 1):
        refusal = refuse_read_only_tools_call(
            {
                "jsonrpc": "2.0",
                "id": 11,
                "method": "tools/call",
                "params": {
                    "name": "agent_bus_read",
                    "arguments": {
                        "tool": "get",
                        "arguments": json.dumps({"mark_read": mark_read}),
                    },
                },
            }
        )
        assert refusal is not None
    os.environ.pop(ULG_MCP_READ_ONLY_ENV, None)
