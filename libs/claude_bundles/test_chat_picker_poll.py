"""Hermetic polls for chat/code model picker mount races."""

from __future__ import annotations

import time
from unittest.mock import AsyncMock, MagicMock

import pytest

from claude_bundles.chat_model_select import (
    _open_picker,
    list_picker_radios,
    select_from_ui,
)
from claude_bundles.chat_picker_poll import (
    PICKER_STEP_DEADLINE_MS,
    PollResult,
    poll_step,
)

pytestmark = pytest.mark.offline


class _MenuRadioPage:
    """Fake page: ``menuitemradio`` labels appear after ``mount_after_ms``."""

    def __init__(self, *, mount_after_ms: int | None) -> None:
        self._mount_after_ms = mount_after_ms
        self._t0 = time.monotonic()
        self._labels: list[str] = []
        self.wait_for_timeout = AsyncMock()
        self.keyboard = MagicMock()
        self.keyboard.press = AsyncMock()

    def _elapsed_ms(self) -> float:
        return (time.monotonic() - self._t0) * 1000

    def _maybe_mount(self) -> None:
        if self._mount_after_ms is None:
            return
        if self._elapsed_ms() >= self._mount_after_ms:
            self._labels = ["Fable 5.2", "Opus 5"]

    async def evaluate(self, script: str, _arg: object | None = None) -> object:
        if "menu_count" in script:
            self._maybe_mount()
            return {
                "menu_count": 1 if self._labels else 0,
                "menuitemradio_count": len(self._labels),
                "visibility_state": "visible",
                "has_focus": True,
                "page_url": "https://claude.ai/new",
            }
        if "menuitemradio" in script:
            self._maybe_mount()
            return list(self._labels)
        if "visibilityState" in script:
            return {
                "menu_count": 1 if self._labels else 0,
                "menuitemradio_count": len(self._labels),
                "visibility_state": "visible",
                "has_focus": True,
                "page_url": "https://claude.ai/new",
            }
        return []

    def locator(self, sel: str):
        loc = MagicMock()
        if 'data-testid="model-selector-dropdown"' in sel:
            loc.count = AsyncMock(return_value=1)
            loc.first = MagicMock()
            loc.first.click = AsyncMock(force=True)
            loc.first.get_attribute = AsyncMock(return_value="Fable 5")
            loc.first.inner_text = AsyncMock(return_value="Fable 5")
            loc.first.is_visible = AsyncMock(return_value=True)
        else:
            loc.count = AsyncMock(return_value=0)
        return loc


@pytest.mark.asyncio
async def test_poll_step_slow_mount_succeeds_within_deadline() -> None:
    page = _MenuRadioPage(mount_after_ms=300)

    async def ready() -> bool:
        return bool(await list_picker_radios(page))

    result = await poll_step(
        page,
        ready=ready,
        act=None,
        max_acts=0,
        deadline_ms=PICKER_STEP_DEADLINE_MS,
        interval_ms=50,
    )
    assert result.ok is True
    assert result.elapsed_ms >= 250
    assert await list_picker_radios(page) == ["Fable 5.2", "Opus 5"]


@pytest.mark.asyncio
async def test_open_picker_never_mounts_returns_empty_radios() -> None:
    page = _MenuRadioPage(mount_after_ms=None)
    poll = await _open_picker(page)
    assert poll.ok is False
    assert await list_picker_radios(page) == []


@pytest.mark.asyncio
async def test_open_picker_slow_mount_succeeds() -> None:
    page = _MenuRadioPage(mount_after_ms=250)
    poll = await _open_picker(page)
    assert poll.ok is True
    assert poll.elapsed_ms < PICKER_STEP_DEADLINE_MS


@pytest.mark.asyncio
async def test_select_from_ui_model_not_in_ui_includes_evidence() -> None:
    page = _MenuRadioPage(mount_after_ms=None)
    with (
        pytest.MonkeyPatch.context() as mp,
    ):
        mp.setattr(
            "claude_bundles.chat_model_select._ensure_picker",
            AsyncMock(return_value=True),
        )
        mp.setattr(
            "claude_bundles.chat_model_select.current_model_label",
            AsyncMock(return_value="Sonnet 5"),
        )
        mp.setattr(
            "claude_bundles.chat_model_select._effort_after_click",
            AsyncMock(return_value=(None, None)),
        )
        mp.setattr(
            "claude_bundles.chat_model_select._expand_more_models",
            AsyncMock(return_value=PollResult(True, 0, 0, 0)),
        )
        result = await select_from_ui(page, "fable-5.2-high", effort="high")

    assert result["ok"] is False
    assert result["step"] == "model_not_in_ui"
    assert "elapsed_ms" in result
    assert "attempts" in result
    assert result["menuitemradio_count"] == 0
    assert "chip_label" in result
    assert result["visibility_state"] == "visible"
