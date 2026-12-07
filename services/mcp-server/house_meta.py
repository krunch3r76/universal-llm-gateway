"""Append a short house-guidance line to MCP tool content for Claude on code.

claude.ai/code does not surface ``ToolResult.meta`` to the model, so open asks,
ledger age, and recent ledger changes are mirrored as a trailing text block in
``content`` (after response-size lean/spill and structured output). Data is read
from the house-bind ledger on the cortex file root only; no per-call cortex API.
"""

from __future__ import annotations

import logging
import os
import re
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any

from fastmcp.server.middleware.middleware import CallNext, Middleware, MiddlewareContext
from fastmcp.tools.base import InputRequiredToolResult, ToolResult
from mcp import types as mt
from mcp_events import record
from request_profile import current_request_metadata

if TYPE_CHECKING:
    from fastmcp import FastMCP

logger = logging.getLogger(__name__)

_CHANGE_WINDOW = timedelta(minutes=15)
_MINUS = "\u2212"
_NEXT_HEADING = "## Next"
_OPEN_ASKS_HEADING = "## Open asks"
_DEFAULT_LEDGER_REL = "notes/tmp/houses/chan_01Y7s9MxEw5qvpiemnBSHJyy/ledger.md"
_WRITTEN_AT_RE = re.compile(
    r"^written_at:\s*(\S+)",
    re.IGNORECASE,
)
_ASK_BULLET_RE = re.compile(r"^- `ask-open-([^`]+)`")
_HOUSE_KEY = "_house"
_ENV_HOUSE_META = "ULG_HOUSE_META"
_ENV_LEDGER_REL = "ULG_HOUSE_LEDGER_REL"
_NEXT_MAX_LEN = 160


@dataclass(frozen=True)
class LedgerView:
    """Parsed house ledger fields used to format the guidance line."""

    written_at: datetime | None
    next_text: str
    ask_keys: tuple[str, ...]


@dataclass
class _LedgerCache:
    mtime_ns: int | None = None
    size: int | None = None
    view: LedgerView | None = None


@dataclass
class _ProcessState:
    prev: LedgerView | None = None
    changed_at: datetime | None = None
    diff_base: LedgerView | None = None
    has_parsed: bool = False


_ledger_cache = _LedgerCache()
_process_state = _ProcessState()


def _house_meta_enabled() -> bool:
    return os.getenv(_ENV_HOUSE_META, "").strip().lower() != "off"


def _ledger_rel_path() -> str:
    rel = os.getenv(_ENV_LEDGER_REL, "").strip()
    return rel or _DEFAULT_LEDGER_REL


def _ledger_uri(rel: str) -> str:
    return f"cortex://{rel.lstrip('/')}"


def _parse_written_at(header_lines: list[str]) -> datetime | None:
    for line in header_lines:
        match = _WRITTEN_AT_RE.match(line.strip())
        if not match:
            continue
        raw = match.group(1)
        try:
            if raw.endswith("Z"):
                return datetime.fromisoformat(raw.replace("Z", "+00:00"))
            parsed = datetime.fromisoformat(raw)
            if parsed.tzinfo is None:
                return parsed.replace(tzinfo=UTC)
            return parsed
        except ValueError:
            return None
    return None


def _section_slice(lines: list[str], heading_prefix: str) -> list[str]:
    start: int | None = None
    for index, line in enumerate(lines):
        if line.startswith(heading_prefix):
            start = index + 1
            break
    if start is None:
        return []
    body: list[str] = []
    for line in lines[start:]:
        if line.startswith("## ") and not line.startswith(heading_prefix):
            break
        if line.startswith("# ") and heading_prefix.startswith("##"):
            break
        body.append(line)
    return body


def _first_nonempty_line(body_lines: list[str]) -> str:
    for line in body_lines:
        stripped = line.strip()
        if stripped:
            return stripped
    return ""


def _truncate_next(text: str) -> str:
    if len(text) <= _NEXT_MAX_LEN:
        return text
    return text[: _NEXT_MAX_LEN - 1] + "\u2026"


def parse_ledger(text: str) -> LedgerView:
    """Parse ledger header, Next prose, and open-ask keys from markdown text."""
    lines = text.splitlines()
    header: list[str] = []
    for line in lines:
        if line.startswith("##"):
            break
        header.append(line)
    written_at = _parse_written_at(header)
    next_body = _section_slice(lines, _NEXT_HEADING)
    next_text = _truncate_next(_first_nonempty_line(next_body))
    open_body = _section_slice(lines, _OPEN_ASKS_HEADING)
    ask_keys: list[str] = []
    for line in open_body:
        match = _ASK_BULLET_RE.match(line.strip())
        if match:
            ask_keys.append(match.group(1))
    return LedgerView(
        written_at=written_at,
        next_text=next_text,
        ask_keys=tuple(ask_keys),
    )


def format_age_label(written_at: datetime | None, now: datetime) -> str:
    """Return ``ledger <age> old`` or ``age unknown`` for the steady/changed tail."""
    if written_at is None:
        return "age unknown"
    delta = now - written_at.astimezone(UTC)
    if delta.total_seconds() < 0:
        delta = timedelta(0)
    seconds = int(delta.total_seconds())
    if seconds < 60:
        age = "0m"
    elif seconds < 3600:
        age = f"{seconds // 60}m"
    elif seconds < 48 * 3600:
        age = f"{seconds // 3600}h"
    else:
        age = f"{seconds // 86400}d"
    return f"ledger {age} old"


def _format_steady_line(view: LedgerView, now: datetime) -> str:
    age_part = format_age_label(view.written_at, now)
    count = len(view.ask_keys)
    if count == 0:
        return f"[house] 0 open asks · {age_part}"
    keys = ", ".join(view.ask_keys)
    return (
        f"[house] {count} open asks: {keys} · {age_part} · md_read ledger.md §Open asks"
    )


def _format_changed_line(
    view: LedgerView,
    prev: LedgerView,
    now: datetime,
    *,
    ledger_rel: str,
) -> str:
    prev_set = set(prev.ask_keys)
    view_set = set(view.ask_keys)
    added = [key for key in view.ask_keys if key not in prev_set]
    removed = [key for key in prev.ask_keys if key not in view_set]
    groups: list[str] = []
    if added:
        groups.append(", ".join(f"+{key}" for key in added))
    if removed:
        groups.append(", ".join(f"{_MINUS}{key}" for key in removed))
    line = "[house] changed:" + (" " + " ".join(groups) if groups else "")
    if prev.next_text != view.next_text and view.next_text:
        line += f" · Next: {view.next_text} · "
    else:
        line += " · "
    count = len(view.ask_keys)
    if count == 0:
        open_part = "0 open"
    else:
        open_part = f"{count} open: {', '.join(view.ask_keys)}"
    age_part = format_age_label(view.written_at, now)
    line += f"{open_part} · {age_part} · {_ledger_uri(ledger_rel)}"
    return line


def format_line(
    view: LedgerView,
    prev: LedgerView | None,
    now: datetime,
    changed_at: datetime | None,
    *,
    ledger_rel: str,
    first_parse: bool,
) -> str:
    """Format steady or changed guidance text for one qualifying tool result."""
    if first_parse or changed_at is None or prev is None:
        return _format_steady_line(view, now)
    if now - changed_at >= _CHANGE_WINDOW:
        return _format_steady_line(view, now)
    return _format_changed_line(view, prev, now, ledger_rel=ledger_rel)


def _cortex_files_root() -> Path:
    from implement_admission.closeout_helpers import cortex_files_root

    return cortex_files_root()


def _read_ledger_bytes(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def _load_ledger_view(path: Path) -> LedgerView | None:
    """Load and parse the ledger file, using stat cache when unchanged."""
    try:
        stat = path.stat()
    except OSError:
        return None
    if (
        _ledger_cache.mtime_ns == stat.st_mtime_ns
        and _ledger_cache.size == stat.st_size
        and _ledger_cache.view is not None
    ):
        return _ledger_cache.view
    try:
        text = _read_ledger_bytes(path)
    except (OSError, UnicodeDecodeError):
        return None
    view = parse_ledger(text)
    _ledger_cache.mtime_ns = stat.st_mtime_ns
    _ledger_cache.size = stat.st_size
    _ledger_cache.view = view
    return view


def _house_line_at(now: datetime) -> str | None:
    """Return the guidance line, or None when the ledger is missing/unreadable."""
    rel = _ledger_rel_path()
    path = _cortex_files_root() / rel
    view = _load_ledger_view(path)
    if view is None:
        return None
    prev = _process_state.prev
    first_parse = not _process_state.has_parsed
    changed = (
        not first_parse
        and prev is not None
        and (
            set(view.ask_keys) != set(prev.ask_keys) or view.next_text != prev.next_text
        )
    )
    if changed:
        _process_state.changed_at = now
        _process_state.diff_base = prev
    line = format_line(
        view,
        _process_state.diff_base,
        now,
        _process_state.changed_at,
        ledger_rel=rel,
        first_parse=first_parse,
    )
    _process_state.prev = view
    _process_state.has_parsed = True
    return line


def _inject_house_key(structured: object, line: str) -> tuple[object, bool]:
    """Return structured content with ``_house`` first when safe to add."""
    if structured is None:
        return None, False
    if not isinstance(structured, dict):
        return structured, False
    if _HOUSE_KEY in structured:
        return structured, False
    return {_HOUSE_KEY: line, **structured}, True


def _append_house_block(result: ToolResult, line: str) -> tuple[ToolResult, bool]:
    blocks = list(result.content or [])
    blocks.append(mt.TextContent(type="text", text=line))
    new_structured, keyed = _inject_house_key(result.structured_content, line)
    update: dict[str, Any] = {"content": blocks}
    if keyed:
        update["structured_content"] = new_structured
    return result.model_copy(update=update), keyed


def _qualifies(tool_name: str, metadata: dict[str, Any]) -> bool:
    if not _house_meta_enabled():
        return False
    if tool_name == "retrieve":
        return False
    if metadata.get("surface") != "code":
        return False
    caller = str(metadata.get("caller_identity") or "")
    return caller.endswith("(Claude)")


def reset_house_meta_state_for_tests() -> None:
    """Clear process memory and ledger cache (tests only)."""
    _process_state.prev = None
    _process_state.changed_at = None
    _process_state.diff_base = None
    _process_state.has_parsed = False
    _ledger_cache.mtime_ns = None
    _ledger_cache.size = None
    _ledger_cache.view = None


class HouseMetaMiddleware(Middleware):
    """Append the house guidance text block after inner middleware returns."""

    async def on_call_tool(
        self,
        context: MiddlewareContext[mt.CallToolRequestParams],
        call_next: CallNext[mt.CallToolRequestParams, ToolResult],
    ) -> ToolResult:
        """Run the tool, then optionally append a trailing ``[house]`` text block."""
        tool_name = getattr(context.message, "name", "") or ""
        metadata = current_request_metadata()
        result = await call_next(context)
        if isinstance(result, InputRequiredToolResult):
            return result
        if result.is_error:
            return result
        if not _qualifies(tool_name, metadata):
            return result
        try:
            line = _house_line_at(datetime.now(UTC))
            if line is None:
                line = "[house] ledger unreadable"
            blocks_before = len(result.content or [])
            appended, keyed = _append_house_block(result, line)
            record(
                "mcp.house_meta.appended",
                tool=tool_name,
                blocks_before=blocks_before,
                blocks_after=len(appended.content or []),
                structured=appended.structured_content is not None,
                line=line[:200],
                keyed=keyed,
            )
            return appended
        except Exception:
            logger.warning("house meta middleware failed", exc_info=True)
            record("mcp.house_meta.failed", tool=tool_name)
            return result


def register_house_meta(mcp: FastMCP) -> None:
    """Register house guidance middleware (outer than response-size guard)."""
    mcp.add_middleware(HouseMetaMiddleware())
