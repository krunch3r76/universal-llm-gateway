"""House guidance line on MCP content for Claude callers on the code surface."""

from __future__ import annotations

import json
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from fastmcp import Client, FastMCP
from fastmcp.exceptions import ToolError
from fastmcp.server.middleware.middleware import CallNext, Middleware, MiddlewareContext
from fastmcp.tools.base import ToolResult
from mcp.types import TextContent

sys.path.insert(0, str(Path(__file__).resolve().parent))

from house_meta import (
    format_line,
    parse_ledger,
    register_house_meta,
    reset_house_meta_state_for_tests,
)
from request_profile import bind_request
from response_size_guard import register_response_guard
from structured_output_emit import register_structured_output_middleware

pytestmark = pytest.mark.offline

_MINUS = "\u2212"
_LEDGER_REL = "notes/tmp/houses/chan_01Y7s9MxEw5qvpiemnBSHJyy/ledger.md"


def _ledger_fixture(
    *,
    written_at: str = "2026-01-01T12:00:00.000Z",
    next_line: str = "Do the trial.",
    asks: tuple[str, ...] = ("alpha", "beta", "gamma"),
) -> str:
    bullets = "\n".join(f"- `ask-open-{key}` (open)" for key in asks)
    count = len(asks)
    return (
        f"house: test\nwritten_at: {written_at} by session_test\n\n"
        f"## Next\n\n{next_line}\n\n"
        f"## Open asks ({count})\n\n{bullets}\n"
    )


@pytest.fixture(autouse=True)
def _reset_house_state() -> None:
    reset_house_meta_state_for_tests()
    yield
    reset_house_meta_state_for_tests()


@pytest.fixture
def cortex_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("CORTEX_FILES_ROOT", str(tmp_path))
    ledger_dir = tmp_path / _LEDGER_REL.rsplit("/", 1)[0]
    ledger_dir.mkdir(parents=True, exist_ok=True)
    return tmp_path


def _write_ledger(root: Path, text: str) -> Path:
    path = root / _LEDGER_REL
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


class _BindClaudeCode(Middleware):
    """Outermost test helper: bind code-surface Claude caller for in-process clients."""

    async def on_call_tool(
        self,
        context: MiddlewareContext,  # type: ignore[type-arg]
        call_next: CallNext,  # type: ignore[type-arg]
    ) -> object:
        with bind_request(
            "default",
            surface="code",
            caller_identity="oauth:test-client(Claude)",
        ):
            return await call_next(context)


def _stack_mcp(*, with_guard: bool = False) -> FastMCP:
    mcp = FastMCP("house-meta-test")
    mcp.add_middleware(_BindClaudeCode())
    register_house_meta(mcp)
    if with_guard:
        register_response_guard(mcp)
    return mcp


def test_steady_form_three_asks_four_minutes_old() -> None:
    now = datetime(2026, 1, 1, 12, 4, 0, tzinfo=UTC)
    written = datetime(2026, 1, 1, 12, 0, 0, tzinfo=UTC)
    view = parse_ledger(
        _ledger_fixture(written_at=written.strftime("%Y-%m-%dT%H:%M:%S.000Z"))
    )
    line = format_line(
        view,
        None,
        now,
        None,
        ledger_rel=_LEDGER_REL,
        first_parse=True,
    )
    assert (
        line
        == "[house] 3 open asks: alpha, beta, gamma · ledger 4m old · md_read ledger.md §Open asks"
    )


def test_changed_form_literals_and_steady_after_window() -> None:
    t0 = datetime(2026, 1, 1, 12, 0, 0, tzinfo=UTC)
    prev = parse_ledger(_ledger_fixture(next_line="First next."))
    view = parse_ledger(
        _ledger_fixture(
            next_line="Second next.",
            asks=("alpha", "delta", "gamma"),
        )
    )
    within = t0 + timedelta(minutes=5)
    changed = format_line(
        view,
        prev,
        within,
        within,
        ledger_rel=_LEDGER_REL,
        first_parse=False,
    )
    assert changed == (
        "[house] changed: +delta "
        f"{_MINUS}beta · Next: Second next. · "
        "3 open: alpha, delta, gamma · ledger 5m old · "
        "cortex://notes/tmp/houses/chan_01Y7s9MxEw5qvpiemnBSHJyy/ledger.md"
    )
    after_window = within + timedelta(minutes=15, seconds=1)
    steady = format_line(
        view,
        prev,
        after_window,
        within,
        ledger_rel=_LEDGER_REL,
        first_parse=False,
    )
    assert (
        steady
        == "[house] 3 open asks: alpha, delta, gamma · ledger 20m old · md_read ledger.md §Open asks"
    )


def test_first_parse_is_steady_not_changed() -> None:
    view = parse_ledger(_ledger_fixture())
    line = format_line(
        view,
        None,
        datetime(2026, 1, 1, 12, 0, 0, tzinfo=UTC),
        None,
        ledger_rel=_LEDGER_REL,
        first_parse=True,
    )
    assert line.startswith("[house] 3 open asks:")


def test_missing_written_at_age_unknown() -> None:
    text = _ledger_fixture(written_at="").replace("written_at:  by", "")
    text = "house: test\n\n## Next\n\nx\n\n## Open asks (0)\n\n"
    view = parse_ledger(text)
    line = format_line(
        view,
        None,
        datetime(2026, 1, 1, 12, 0, 0, tzinfo=UTC),
        None,
        ledger_rel=_LEDGER_REL,
        first_parse=True,
    )
    assert "age unknown" in line
    assert "old" not in line.split("age unknown")[-1]


@pytest.mark.asyncio
async def test_plain_tool_appends_trailing_house_block(cortex_root: Path) -> None:
    _write_ledger(cortex_root, _ledger_fixture())
    mcp = _stack_mcp()

    @mcp.tool()
    def ping() -> str:
        return "ok"

    client = Client(mcp)
    async with client:
        result = await client.call_tool("ping", {})
    assert len(result.content) == 2
    assert result.content[0].text == "ok"  # type: ignore[union-attr]
    assert result.content[1].text.startswith("[house] ")  # type: ignore[union-attr]


@pytest.mark.asyncio
async def test_structured_content_unchanged_with_trailing_block(
    cortex_root: Path,
) -> None:
    _write_ledger(cortex_root, _ledger_fixture())
    mcp = FastMCP("structured-house")
    mcp.add_middleware(_BindClaudeCode())
    register_house_meta(mcp)
    register_structured_output_middleware(mcp)

    payload = {"status": "ok", "value": 1}

    @mcp.tool()
    def fs_read() -> ToolResult:
        return ToolResult(
            content=[TextContent(type="text", text=json.dumps(payload))],
            structured_content=dict(payload),
        )

    client = Client(mcp)
    async with client:
        before = await client.call_tool("fs_read", {})
        after = await client.call_tool("fs_read", {})
    assert before.structured_content == payload
    assert after.structured_content == payload
    assert len(before.content) == 2
    assert before.content[0].text == json.dumps(payload)  # type: ignore[union-attr]
    assert before.content[-1].text.startswith("[house] ")  # type: ignore[union-attr]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("metadata", "tool"),
    [
        ({"surface": "life", "caller_identity": "oauth:x(Claude)"}, "ping"),
        ({"surface": "code", "caller_identity": "cursor"}, "ping"),
        ({"surface": "code", "caller_identity": "oauth:x"}, "ping"),
        ({"surface": "code", "caller_identity": "oauth:x(Claude)"}, "retrieve"),
    ],
)
async def test_no_block_when_excluded(
    cortex_root: Path,
    metadata: dict[str, str],
    tool: str,
) -> None:
    _write_ledger(cortex_root, _ledger_fixture())
    mcp = FastMCP("exclude")

    class _Bind(Middleware):
        async def on_call_tool(
            self, ctx: MiddlewareContext, call_next: CallNext
        ) -> object:  # type: ignore[type-arg]
            with bind_request("default", **metadata):
                return await call_next(ctx)

    mcp.add_middleware(_Bind())
    register_house_meta(mcp)

    @mcp.tool()
    def ping() -> str:
        return "ok"

    if tool == "retrieve":

        @mcp.tool()
        def retrieve() -> str:
            return "ok"

    client = Client(mcp)
    async with client:
        result = await client.call_tool(tool, {})
    assert len(result.content) == 1


@pytest.mark.asyncio
async def test_ulg_house_meta_off(
    cortex_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ULG_HOUSE_META", "off")
    _write_ledger(cortex_root, _ledger_fixture())
    mcp = _stack_mcp()

    @mcp.tool()
    def ping() -> str:
        return "ok"

    client = Client(mcp)
    async with client:
        result = await client.call_tool("ping", {})
    assert len(result.content) == 1


@pytest.mark.asyncio
async def test_raising_plain_tool_no_house_line(cortex_root: Path) -> None:
    _write_ledger(cortex_root, _ledger_fixture())
    mcp = _stack_mcp()

    @mcp.tool()
    def boom() -> str:
        raise RuntimeError("nope")

    client = Client(mcp)
    async with client:
        with pytest.raises(Exception, match="nope"):
            await client.call_tool("boom", {}, raise_on_error=True)


@pytest.mark.asyncio
async def test_allowlisted_toolerror_no_house_block(cortex_root: Path) -> None:
    _write_ledger(cortex_root, _ledger_fixture())
    mcp = _stack_mcp()
    register_structured_output_middleware(mcp)

    @mcp.tool()
    def fs_read() -> str:
        raise ToolError("denied")

    client = Client(mcp)
    async with client:
        result = await client.call_tool("fs_read", {}, raise_on_error=False)
    assert result.is_error is True
    assert all("[house]" not in (getattr(b, "text", "") or "") for b in result.content)


@pytest.mark.asyncio
async def test_missing_ledger_unreadable(cortex_root: Path) -> None:
    mcp = _stack_mcp()

    @mcp.tool()
    def ping() -> str:
        return "ok"

    client = Client(mcp)
    async with client:
        result = await client.call_tool("ping", {})
    assert result.content[-1].text == "[house] ledger unreadable"  # type: ignore[union-attr]


@pytest.mark.asyncio
async def test_ledger_read_cached_when_stat_unchanged(
    cortex_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = _write_ledger(cortex_root, _ledger_fixture())
    reads = {"count": 0}
    real_read_text = path.read_text

    def counting_read(self: Path, *args: Any, **kwargs: Any) -> str:
        if self == path:
            reads["count"] += 1
        return real_read_text(encoding="utf-8")

    monkeypatch.setattr(Path, "read_text", counting_read)
    mcp = _stack_mcp()

    @mcp.tool()
    def ping() -> str:
        return "ok"

    client = Client(mcp)
    async with client:
        await client.call_tool("ping", {})
        await client.call_tool("ping", {})
    assert reads["count"] == 1


@pytest.mark.asyncio
async def test_fs_lean_minified_then_house_block(cortex_root: Path) -> None:
    _write_ledger(cortex_root, _ledger_fixture())
    mcp = _stack_mcp(with_guard=True)

    payload = {
        "items": [{"id": f"n{i}", "name": f"Name {i}"} for i in range(80)],
        "valid_until": None,
    }

    def _fs_fat_result() -> ToolResult:
        text = json.dumps(payload, indent=2, ensure_ascii=False)
        return ToolResult(
            content=[TextContent(type="text", text=text)],
            structured_content=dict(payload),
        )

    @mcp.tool()
    def fs() -> ToolResult:
        return _fs_fat_result()

    client = Client(mcp)
    async with client:
        result = await client.call_tool("fs", {})
    baseline_mcp = FastMCP("house-meta-baseline")
    baseline_mcp.add_middleware(_BindClaudeCode())
    register_response_guard(baseline_mcp)

    @baseline_mcp.tool(name="fs")
    def fs_without_house() -> ToolResult:
        return _fs_fat_result()

    lean_text = result.content[0].text  # type: ignore[union-attr]
    assert json.loads(lean_text) == payload
    assert len(lean_text.encode("utf-8")) < len(
        json.dumps(payload, indent=2, ensure_ascii=False).encode("utf-8")
    )
    async with Client(baseline_mcp) as baseline_client:
        baseline = await baseline_client.call_tool("fs", {})
    assert lean_text == baseline.content[0].text  # type: ignore[union-attr]
    assert len(result.content) == len(baseline.content) + 1
    assert result.content[-1].text.startswith("[house] ")  # type: ignore[union-attr]


@pytest.mark.asyncio
async def test_appended_event_on_qualifying_call_only(
    cortex_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    captured: list[tuple[str, dict[str, Any]]] = []

    def _record(signal: str, **kwargs: Any) -> None:
        captured.append((signal, kwargs))

    monkeypatch.setattr("house_meta.record", _record)
    _write_ledger(cortex_root, _ledger_fixture())
    mcp = _stack_mcp()

    @mcp.tool()
    def ping() -> str:
        return "ok"

    client = Client(mcp)
    async with client:
        result = await client.call_tool("ping", {})
    assert len(captured) == 1
    signal, fields = captured[0]
    assert signal == "mcp.house_meta.appended"
    assert fields["tool"] == "ping"
    assert fields["blocks_before"] == 1
    assert fields["blocks_after"] == 2
    assert fields["structured"] == (result.structured_content is not None)
    assert fields["line"].startswith("[house] ")

    captured.clear()
    mcp_cursor = FastMCP("house-cursor")

    class _BindCursor(Middleware):
        async def on_call_tool(
            self, ctx: MiddlewareContext, call_next: CallNext
        ) -> object:  # type: ignore[type-arg]
            with bind_request("default", surface="code", caller_identity="cursor"):
                return await call_next(ctx)

    mcp_cursor.add_middleware(_BindCursor())
    register_house_meta(mcp_cursor)

    @mcp_cursor.tool()
    def ping_cursor() -> str:
        return "ok"

    async with Client(mcp_cursor) as cursor_client:
        await cursor_client.call_tool("ping_cursor", {})
    assert captured == []


@pytest.mark.asyncio
async def test_integration_changed_form_after_ledger_rewrite(cortex_root: Path) -> None:
    _write_ledger(cortex_root, _ledger_fixture(next_line="First next."))
    mcp = _stack_mcp()

    @mcp.tool()
    def ping() -> str:
        return "ok"

    client = Client(mcp)
    async with client:
        first = await client.call_tool("ping", {})
    assert "changed:" not in first.content[-1].text  # type: ignore[union-attr]

    _write_ledger(
        cortex_root,
        _ledger_fixture(next_line="Second next.", asks=("alpha", "delta", "gamma")),
    )
    async with client:
        second = await client.call_tool("ping", {})
    tail = second.content[-1].text  # type: ignore[union-attr]
    assert "changed:" in tail
    assert "Second next." in tail
    assert "+delta" in tail
    assert f"{_MINUS}beta" in tail
    assert "changed:  ·" not in tail
    async with client:
        third = await client.call_tool("ping", {})
    assert third.content[-1].text == tail  # type: ignore[union-attr]
