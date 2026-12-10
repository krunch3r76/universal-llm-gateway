"""Stdio MCP middlebox — contract ``tools/list`` filter + steer inject.

Every nest crosses this bidirectional JSON-RPC proxy (``fastmcp-remote`` child).
When ``ULG_MCP_CONTRACT`` is ``implement`` or ``pure-mechanical``, upstream
``tools/list`` responses are trimmed to ``contract_primary_domains``. Those
seats may call ``team_dispatch`` only in the G6 review shape
(``libs/g6_review_class.py``); every other ``team_dispatch`` tools/call is
refused here and never forwarded. Steer directives append as a second
``result.content`` block on ``tools/call`` responses only
(``mcp_bridge_steer_inject``).
"""

from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
import threading
from pathlib import Path
from typing import Any, BinaryIO

_REPO_ROOT = Path(__file__).resolve().parent.parent
_MCP_SERVER_DIR = _REPO_ROOT / "services" / "mcp-server"
_LIBS_DIR = _REPO_ROOT / "libs"
for _path in (_LIBS_DIR, _MCP_SERVER_DIR):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

from endpoint_surface import derive_contract_primary_tools  # noqa: E402
from g6_review_class import refuse_filtered_tools_call  # noqa: E402

from scripts.mcp_bridge_generate_ledger import GenerateObserver  # noqa: E402
from scripts.mcp_bridge_steer_inject import (  # noqa: E402
    CURSOR_SDK_DISPATCH_ID_ENV,
    append_steer_text,
    consume_next_steer_envelope,
)

ULG_MCP_CONTRACT_ENV = "ULG_MCP_CONTRACT"
ULG_MCP_READ_ONLY_ENV = "ULG_MCP_READ_ONLY"
ULG_DISPATCH_THREAD_ENV = "ULG_DISPATCH_THREAD_ID"
ULG_STAMP_CALLER_DISPATCH_ID_ENV = "ULG_STAMP_CALLER_DISPATCH_ID"
_STAMP_CALLER_DISPATCH_ID_ON = frozenset({"1", "true", "yes", "on"})
FILTERED_CONTRACTS: frozenset[str] = frozenset({"implement", "pure-mechanical"})
_LIFE_ONLY_TOOLS: frozenset[str] = frozenset(
    {"imprint", "recall", "delegate", "notify"}
)
_HIDDEN_FROM_IMPLEMENT: frozenset[str] = frozenset(
    {
        # Not the call gate. Enforcement is refuse_filtered_tools_call plus
        # contract_primary_domains. This set is unused documentation of names
        # the implement allow list still omits.
        "rag",
        "retrieve",
        "cursor_request",
        "pipeline",
        "panel_dispatch",
    }
)


def contract_from_env(env: dict[str, str] | None = None) -> str:
    """Return normalized ``ULG_MCP_CONTRACT`` value (may be empty)."""
    source = env if env is not None else os.environ
    return (source.get(ULG_MCP_CONTRACT_ENV) or "").strip().lower()


def read_only_from_env(env: dict[str, str] | None = None) -> bool:
    """True when the read-only MCP allow-list is armed (exact value ``"1"``)."""
    source = env if env is not None else os.environ
    return (source.get(ULG_MCP_READ_ONLY_ENV) or "").strip() == "1"


READ_ONLY_MCP_TOOL_NAMES: frozenset[str] = frozenset(
    {
        "fs_read",
        "cortex_read",
        "agent_bus_read",
        "grok_routing_read",
        "web_tab_read",
        "tool_search",
        "retrieve",
        "rag",
        "team_dispatch",
    }
)
_READ_ONLY_REFUSED_CORTEX_TOOLS = frozenset({"activate", "fill_gaps", "review_queue"})
_READ_ONLY_REFUSED_AGENT_BUS_TOOLS = frozenset({"fetch_unread", "wait"})
_READ_ONLY_TEAM_DISPATCH_OPS = frozenset({"ledger", "registry", "occupancy"})


def should_filter_stdio(env: dict[str, str] | None = None) -> bool:
    """True when the bridge must proxy and filter instead of execve."""
    source = env if env is not None else os.environ
    if read_only_from_env(source):
        return True
    return contract_from_env(source) in FILTERED_CONTRACTS


def _read_only_refusal(
    message: dict[str, Any], *, tool: str, detail: str
) -> dict[str, Any]:
    return {
        "jsonrpc": "2.0",
        "id": message.get("id"),
        "error": {
            "code": -32602,
            "message": f"read_only_dispatch_refused: tool={tool!r} {detail}",
        },
    }


def _parse_tools_call_arguments(
    message: dict[str, Any],
    params: dict[str, Any],
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    """Return ``(arguments, refusal)`` — one of the pair is non-``None``."""
    tool = str(params.get("name", ""))
    arguments = params.get("arguments")
    if isinstance(arguments, str):
        try:
            arguments = json.loads(arguments)
        except json.JSONDecodeError:
            return None, _read_only_refusal(
                message, tool=tool, detail="arguments are not valid JSON"
            )
    if not isinstance(arguments, dict):
        return None, _read_only_refusal(
            message, tool=tool, detail="arguments must be a JSON object"
        )
    return arguments, None


def _parse_json_string_field(value: Any) -> tuple[dict[str, Any] | None, bool]:
    """Parse nested JSON ``arguments`` string; ``ok=False`` when unparseable."""
    if isinstance(value, dict):
        return value, True
    if not isinstance(value, str):
        return {}, True
    try:
        parsed = json.loads(value)
    except json.JSONDecodeError:
        return None, False
    if not isinstance(parsed, dict):
        return None, False
    return parsed, True


def refuse_read_only_tools_call(
    message: dict[str, Any],
    *,
    env: dict[str, str] | None = None,
) -> dict[str, Any] | None:
    """Refuse disallowed MCP ``tools/call`` before forwarding (read-only dispatches)."""
    if not read_only_from_env(env):
        return None
    if message.get("method") != "tools/call":
        return None
    params = message.get("params")
    if not isinstance(params, dict):
        return _read_only_refusal(message, tool="", detail="params must be an object")
    tool = params.get("name")
    if not isinstance(tool, str):
        return _read_only_refusal(message, tool="", detail="missing tool name")
    if tool not in READ_ONLY_MCP_TOOL_NAMES:
        return _read_only_refusal(
            message, tool=tool, detail="not on read-only allow-list"
        )
    args, refusal = _parse_tools_call_arguments(message, params)
    if refusal is not None:
        return refusal
    assert args is not None
    if tool == "fs_read":
        return None
    if tool == "cortex_read":
        sub = str(args.get("tool") or "").strip()
        if sub in _READ_ONLY_REFUSED_CORTEX_TOOLS:
            return _read_only_refusal(message, tool=tool, detail=f"op {sub!r} excluded")
        inner, ok = _parse_json_string_field(args.get("arguments"))
        if not ok:
            return _read_only_refusal(
                message, tool=tool, detail="nested arguments are not valid JSON"
            )
        return None
    if tool == "agent_bus_read":
        sub = str(args.get("tool") or "").strip()
        if sub in _READ_ONLY_REFUSED_AGENT_BUS_TOOLS:
            return _read_only_refusal(message, tool=tool, detail=f"op {sub!r} excluded")
        inner, ok = _parse_json_string_field(args.get("arguments"))
        if not ok:
            return _read_only_refusal(
                message, tool=tool, detail="nested arguments are not valid JSON"
            )
        inner = inner or {}
        if "mark_read" in inner:
            return _read_only_refusal(
                message, tool=tool, detail="mark_read moves read pointers"
            )
        if "harvest" in inner and inner.get("harvest") is not False:
            return _read_only_refusal(
                message, tool=tool, detail="harvest must be JSON false when present"
            )
        return None
    if tool == "grok_routing_read":
        return None
    if tool == "tool_search":
        return None
    if tool == "retrieve":
        return None
    if tool == "web_tab_read":
        op = str(args.get("op") or "").strip()
        if op != "status":
            return _read_only_refusal(
                message, tool=tool, detail="only op=status is allowed"
            )
        return None
    if tool == "rag":
        op = str(args.get("op") or "").strip()
        inner, ok = _parse_json_string_field(args.get("arguments"))
        if not ok:
            return _read_only_refusal(
                message, tool=tool, detail="arguments are not valid JSON"
            )
        if op != "search":
            return _read_only_refusal(
                message, tool=tool, detail="only op=search is allowed"
            )
        return None
    if tool == "team_dispatch":
        op = str(args.get("op") or "").strip()
        if op not in _READ_ONLY_TEAM_DISPATCH_OPS:
            return _read_only_refusal(
                message, tool=tool, detail=f"op {op!r} not on read-only allow-list"
            )
        return None
    return _read_only_refusal(message, tool=tool, detail="not classified")


def caller_dispatch_id_stamp_enabled(env: dict[str, str] | None = None) -> bool:
    """Return whether the bridge may send caller_dispatch_id on resume_of.

    Defaults off. GIW copies the parent environment into the bridge
    subprocess, so the switch is ``ULG_STAMP_CALLER_DISPATCH_ID`` there.
    Leave it unset until mcp, stargate, and GIW all accept the field.
    """
    source = env if env is not None else os.environ
    raw = (source.get(ULG_STAMP_CALLER_DISPATCH_ID_ENV) or "").strip().lower()
    return raw in _STAMP_CALLER_DISPATCH_ID_ON


def resolve_contract_allow_list(
    contract: str,
    *,
    canonical_yaml_path: Path | None = None,
) -> frozenset[str]:
    """Derive dispatcher tool names permitted for *contract*."""
    return derive_contract_primary_tools(contract, canonical_yaml_path)


def filter_tools_list_payload(
    payload: dict[str, Any],
    allow: frozenset[str],
) -> dict[str, Any]:
    """Return *payload* with ``result.tools`` trimmed to *allow* names."""
    result = payload.get("result")
    if not isinstance(result, dict):
        return payload
    tools = result.get("tools")
    if not isinstance(tools, list):
        return payload
    filtered = [
        tool
        for tool in tools
        if isinstance(tool, dict) and str(tool.get("name", "")) in allow
    ]
    if filtered is tools:
        return payload
    return {**payload, "result": {**result, "tools": filtered}}


def read_framed_message(stream: BinaryIO) -> dict[str, Any] | None:
    """Read one MCP stdio message.

    MCP stdio transport is newline-delimited JSON (one object per line), not
    LSP ``Content-Length`` framing — Cursor and ``fastmcp-remote`` both speak
    NDJSON, so a header-based reader blocks forever and the handshake never
    completes. Blank lines are skipped; EOF returns ``None``.
    """
    while True:
        line = stream.readline()
        if not line:
            return None
        if not line.strip():
            continue
        parsed = json.loads(line.decode("utf-8"))
        if not isinstance(parsed, dict):
            raise ValueError("MCP stdio message must be a JSON object")
        return parsed


def write_framed_message(stream: BinaryIO, payload: dict[str, Any]) -> None:
    """Write one MCP stdio message as a single NDJSON line."""
    body = json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode(
        "utf-8"
    )
    stream.write(body)
    stream.write(b"\n")
    stream.flush()


def _is_tools_call_result(
    message: dict[str, Any],
    pending_methods: dict[Any, str],
) -> bool:
    msg_id = message.get("id")
    if msg_id is None or "method" in message:
        return False
    if pending_methods.get(msg_id) != "tools/call":
        return False
    if message.get("error"):
        return False
    result = message.get("result")
    if not isinstance(result, dict):
        return False
    if result.get("isError") is True:
        return False
    content = result.get("content")
    return isinstance(content, list) and bool(content)


def _maybe_inject_steer(
    message: dict[str, Any], pending_methods: dict[Any, str]
) -> dict[str, Any]:
    if not _is_tools_call_result(message, pending_methods):
        return message
    dispatch_id = os.environ.get(CURSOR_SDK_DISPATCH_ID_ENV, "").strip()
    if not dispatch_id:
        return message
    envelope = consume_next_steer_envelope(dispatch_id, delivered_via="mcp_bridge")
    if not envelope:
        return message
    return append_steer_text(message, envelope)


def _copy_upstream(
    upstream: BinaryIO,
    downstream: BinaryIO,
    *,
    allow: frozenset[str] | None,
    pending_methods: dict[Any, str],
    client_out_lock: threading.Lock | None = None,
    observer: GenerateObserver | None = None,
) -> None:
    while True:
        message = read_framed_message(upstream)
        if message is None:
            break
        if allow is not None:
            message = filter_tools_list_payload(message, allow)
        if observer is not None:
            observer.on_result(message)
        message = _maybe_inject_steer(message, pending_methods)
        if client_out_lock is None:
            write_framed_message(downstream, message)
        else:
            with client_out_lock:
                write_framed_message(downstream, message)


def _argument_blank(value: Any) -> bool:
    return not (isinstance(value, str) and value.strip())


def ledger_dispatch_holder_lookup(dispatch_id: str) -> str | None:
    """Read ``caller_agent`` for a dispatch row from the cursor-sdk ledger."""
    try:
        from services.git_integration_worker.cursor_dispatch_ledger import (
            resolve_cursor_sdk_dispatch_ledger_path,
        )

        stamp = (dispatch_id or "").strip()
        if not stamp:
            return None
        db_path = resolve_cursor_sdk_dispatch_ledger_path()
        if not db_path.is_file():
            return None
        try:
            conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=2.0)
        except sqlite3.Error:
            return None
        try:
            conn.row_factory = sqlite3.Row
            row = conn.execute(
                "SELECT caller_agent FROM cursor_sdk_dispatches WHERE dispatch_id=?",
                (stamp,),
            ).fetchone()
        except sqlite3.Error:
            return None
        finally:
            conn.close()
        if row is None:
            return None
        holder = str(row["caller_agent"] or "").strip()
        return holder or None
    except Exception:
        return None


def stamp_team_dispatch_claim_defaults(
    message: dict[str, Any],
    *,
    dispatch_id: str,
) -> dict[str, Any]:
    """Stamp claim_update/claim_release with bridge dispatch identity.

    When ``dispatch_id`` is non-empty after strip: always set
    ``caller_dispatch_id``; default ``claim_id`` only when blank; inject
    ``caller_agent`` from the ledger only when ``claim_id`` was defaulted.
    The hub MCP server must not read ``CURSOR_SDK_DISPATCH_ID``.
    """
    if message.get("method") != "tools/call":
        return message
    params = message.get("params")
    if not isinstance(params, dict) or params.get("name") != "team_dispatch":
        return message
    arguments = params.get("arguments")
    if isinstance(arguments, str):
        try:
            arguments = json.loads(arguments)
        except json.JSONDecodeError:
            return message
    if not isinstance(arguments, dict):
        return message
    op = arguments.get("op")
    if op not in ("claim_update", "claim_release"):
        return message
    stamp = (dispatch_id or "").strip()
    if not stamp:
        return message
    stamped = dict(arguments)
    bridge_defaulted_claim_id = _argument_blank(arguments.get("claim_id"))
    if bridge_defaulted_claim_id:
        stamped["claim_id"] = stamp
    if caller_dispatch_id_stamp_enabled():
        stamped["caller_dispatch_id"] = stamp
    elif "caller_dispatch_id" in stamped:
        stripped = dict(stamped)
        stripped.pop("caller_dispatch_id", None)
        stamped = stripped
    if bridge_defaulted_claim_id and _argument_blank(stamped.get("caller_agent")):
        holder = ledger_dispatch_holder_lookup(stamp)
        if holder:
            stamped["caller_agent"] = holder
    if stamped == arguments:
        return message
    new_params = dict(params)
    new_params["arguments"] = stamped
    new_message = dict(message)
    new_message["params"] = new_params
    return new_message


def refuse_conductor_descended_manage(
    message: dict[str, Any],
    *,
    dispatch_id: str,
    lookup: Any | None = None,
) -> dict[str, Any] | None:
    """Refuse state-changing ``manage`` before it is forwarded.

    *dispatch_id* is the GIW-stamped bridge env, not the tool argument. Omitting
    ``caller_dispatch_id`` does not skip this gate. An empty stamp (no
    cursor-sdk dispatch context) is forwarded.
    """
    stamp = (dispatch_id or "").strip()
    if not stamp or message.get("method") != "tools/call":
        return None
    params = message.get("params")
    if not isinstance(params, dict) or params.get("name") != "manage":
        return None
    arguments = params.get("arguments")
    if isinstance(arguments, str):
        try:
            arguments = json.loads(arguments)
        except json.JSONDecodeError:
            arguments = {}
    if not isinstance(arguments, dict):
        arguments = {}
    action = str(arguments.get("action") or "")
    from implement_admission.conductor_descent import (
        conductor_descended_manage_action_refused,
        descends_from_conductor,
        ledger_lineage_lookup,
        refusal_body,
    )

    reader = lookup if lookup is not None else ledger_lineage_lookup
    try:
        descended = descends_from_conductor(stamp, reader)
    except Exception as exc:
        print(
            f"mcp-bridge: conductor descent lookup failed dispatch_id={stamp}: {exc}",
            file=sys.stderr,
            flush=True,
        )
        return None
    if not descended:
        return None
    force = bool(arguments.get("force"))
    if not conductor_descended_manage_action_refused(action, force=force):
        return None
    body = refusal_body()
    return {
        "jsonrpc": "2.0",
        "id": message.get("id"),
        "error": {
            "code": -32602,
            "message": body["error"],
            "data": {"reason": body["reason"]},
        },
    }


def stamp_resume_caller_dispatch_id(
    message: dict[str, Any],
    *,
    dispatch_id: str,
) -> dict[str, Any]:
    """Stamp the bridge dispatch id onto resume_of generate calls.

    The stamp stays off unless ``ULG_STAMP_CALLER_DISPATCH_ID`` is on. While
    off, a model-supplied ``caller_dispatch_id`` is removed so an MCP,
    stargate, or GIW process still on the old extra=forbid signature never
    sees the field. While on, ``team_dispatch`` ``op=generate`` with
    ``resume_of`` set gets ``caller_dispatch_id`` overwritten from the bridge
    stamp. ``to_thread`` and generates without ``resume_of`` are unchanged.
    An empty stamp leaves arguments unchanged, including a model-supplied id.
    """
    if message.get("method") != "tools/call":
        return message
    params = message.get("params")
    if not isinstance(params, dict) or params.get("name") != "team_dispatch":
        return message
    arguments = params.get("arguments")
    if isinstance(arguments, str):
        try:
            arguments = json.loads(arguments)
        except json.JSONDecodeError:
            return message
    if not isinstance(arguments, dict):
        return message
    if not caller_dispatch_id_stamp_enabled():
        if "caller_dispatch_id" not in arguments:
            return message
        stripped = dict(arguments)
        stripped.pop("caller_dispatch_id", None)
        new_params = dict(params)
        new_params["arguments"] = stripped
        new_message = dict(message)
        new_message["params"] = new_params
        return new_message
    stamp = (dispatch_id or "").strip()
    if not stamp:
        return message
    if arguments.get("op") != "generate" or not arguments.get("resume_of"):
        return message
    stamped = dict(arguments)
    stamped["caller_dispatch_id"] = stamp
    new_params = dict(params)
    new_params["arguments"] = stamped
    new_message = dict(message)
    new_message["params"] = new_params
    return new_message


def _copy_downstream(
    downstream: BinaryIO,
    upstream: BinaryIO,
    *,
    pending_methods: dict[Any, str],
    review_gate: bool = False,
    allow: frozenset[str] | None = None,
    seat_thread: str | None = None,
    client_out: BinaryIO | None = None,
    client_out_lock: threading.Lock | None = None,
    observer: GenerateObserver | None = None,
    conductor_dispatch_id: str = "",
    conductor_lookup: Any | None = None,
    child_env: dict[str, str] | None = None,
) -> None:
    while True:
        message = read_framed_message(upstream)
        if message is None:
            break
        descent_refusal = refuse_conductor_descended_manage(
            message,
            dispatch_id=conductor_dispatch_id,
            lookup=conductor_lookup,
        )
        if descent_refusal is not None:
            if client_out is None:
                raise RuntimeError("conductor manage refusal requires client_out")
            if client_out_lock is None:
                write_framed_message(client_out, descent_refusal)
            else:
                with client_out_lock:
                    write_framed_message(client_out, descent_refusal)
            continue
        read_only_refusal = refuse_read_only_tools_call(message, env=child_env)
        if read_only_refusal is not None:
            if client_out is None:
                raise RuntimeError("read_only refusal requires client_out")
            if client_out_lock is None:
                write_framed_message(client_out, read_only_refusal)
            else:
                with client_out_lock:
                    write_framed_message(client_out, read_only_refusal)
            continue
        if review_gate and allow is not None:
            refusal = refuse_filtered_tools_call(
                message, allow=allow, seat_thread=seat_thread
            )
            if refusal is not None:
                if client_out is None:
                    raise RuntimeError("review gate refusal requires client_out")
                if client_out_lock is None:
                    write_framed_message(client_out, refusal)
                else:
                    with client_out_lock:
                        write_framed_message(client_out, refusal)
                continue
        message = stamp_resume_caller_dispatch_id(
            message, dispatch_id=conductor_dispatch_id
        )
        message = stamp_team_dispatch_claim_defaults(
            message, dispatch_id=conductor_dispatch_id
        )
        msg_id = message.get("id")
        method = message.get("method")
        if msg_id is not None and isinstance(method, str):
            pending_methods[msg_id] = method
        if observer is not None:
            observer.on_request(message)
        write_framed_message(downstream, message)


def run_filtered_stdio_proxy(
    *,
    child_cmd: str,
    child_args: list[str],
    child_env: dict[str, str],
    allow: frozenset[str] | None,
) -> int:
    """Spawn *child_cmd* and bidirectionally proxy stdio with optional list filter."""
    proc = subprocess.Popen(
        [child_cmd, *child_args],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=sys.stderr,
        env=child_env,
    )
    assert proc.stdin is not None
    assert proc.stdout is not None

    pending_methods: dict[Any, str] = {}
    upstream_err: list[BaseException] = []
    client_out_lock = threading.Lock()
    # Records the CDP generates this dispatch fires (friction 34156); the
    # bridge env carries both the dispatch id and the shared steer spool.
    observer = GenerateObserver.from_env(child_env)

    def _upstream_worker() -> None:
        try:
            _copy_upstream(
                proc.stdout,
                sys.stdout.buffer,
                allow=allow,
                pending_methods=pending_methods,
                client_out_lock=client_out_lock,
                observer=observer,
            )
        except BaseException as exc:  # noqa: BLE001
            upstream_err.append(exc)
        finally:
            try:
                proc.stdout.close()
            except OSError:
                pass

    ro_gate = read_only_from_env(child_env)
    contract_gate = (
        allow is not None and not ro_gate and contract_from_env(child_env) in FILTERED_CONTRACTS
    )
    thread = threading.Thread(target=_upstream_worker, name="mcp-bridge-upstream")
    thread.start()
    try:
        _copy_downstream(
            proc.stdin,
            sys.stdin.buffer,
            pending_methods=pending_methods,
            review_gate=contract_gate,
            allow=allow,
            seat_thread=(child_env.get(ULG_DISPATCH_THREAD_ENV) or "").strip() or None,
            client_out=sys.stdout.buffer,
            client_out_lock=client_out_lock,
            observer=observer,
            conductor_dispatch_id=(
                child_env.get(CURSOR_SDK_DISPATCH_ID_ENV) or ""
            ).strip(),
            child_env=child_env,
        )
    finally:
        try:
            proc.stdin.close()
        except OSError:
            pass
        thread.join()
    proc.wait()
    if upstream_err:
        raise upstream_err[0]
    return proc.returncode or 0
