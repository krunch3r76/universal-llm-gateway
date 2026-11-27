"""Rebuild MCP Image is a gated TUI call; manage rebuild stays refused."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from scripts.model_manager.ui.view.screens.services import ServicesScreen

_REPO = Path(__file__).resolve().parents[5]


@pytest.mark.asyncio
async def test_rebuild_mcp_uses_gated_no_cache_path() -> None:
    screen = type("Host", (), {})()
    seen: dict[str, object] = {}

    class _Controller:
        async def rebuild_mcp(self, *, no_cache: bool = False) -> str:
            return f"no_cache={no_cache}"

    class _App:
        service_controller = _Controller()

    async def _gated(action, service, lifecycle, before_release=None):
        del before_release
        seen["action"] = action
        seen["service"] = service
        seen["message"] = await lifecycle()
        return True

    screen.app = _App()
    screen._run_gated_action = _gated
    screen._refresh_status = lambda: seen.__setitem__("refreshed", True)

    real_sleep = asyncio.sleep

    async def _sleep(_seconds: float) -> None:
        return None

    asyncio.sleep = _sleep  # type: ignore[assignment]
    try:
        await ServicesScreen._rebuild_mcp(screen)
    finally:
        asyncio.sleep = real_sleep  # type: ignore[assignment]

    assert seen["action"] == "rebuild"
    assert seen["service"] == "mcp"
    assert seen["message"] == "no_cache=True"
    assert seen["refreshed"] is True


def test_manage_rebuild_predicate_text_only() -> None:
    source = (_REPO / "services/mcp-server/tools/manage.py").read_text()
    start = source.index('if action == "rebuild" and service in {"gateway", "mcp"}')
    window = source[start : start + 900]
    assert "rebuild is forbidden" in window
    assert "Services → Rebuild" in window
    assert "MCP Image" in window
    assert "Build Image" not in window
    assert 'service in {"gateway", "mcp"}' in window
