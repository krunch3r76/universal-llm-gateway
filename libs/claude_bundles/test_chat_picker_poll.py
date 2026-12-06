"""Hermetic polls for chat/code model picker mount races and toggle discipline."""

from __future__ import annotations

import asyncio
import time
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from claude_bundles import chat_model_effort as cme
from claude_bundles.chat_model_select import (
    _attach_picker_failure,
    _expand_more_models,
    _open_picker,
    list_picker_radios,
    select_from_ui,
)
from claude_bundles.chat_picker_poll import (
    PICKER_STEP_DEADLINE_MS,
    PollResult,
    collect_chat_picker_failure_evidence,
    open_toggle_step,
    poll_step,
)
from claude_bundles.project_ask import (
    _open_code_surface_model_menu,
)

pytestmark = pytest.mark.offline


class _ToggleMenuState:
    """Models a toggle: click while open closes; content mounts after ``mount_after_ms``."""

    def __init__(self, *, mount_after_ms: int | None) -> None:
        self.mount_after_ms = mount_after_ms
        self._t0 = time.monotonic()
        self.open = False
        self.mounted = False
        self.click_count = 0

    def _elapsed_ms(self) -> float:
        return (time.monotonic() - self._t0) * 1000

    def click(self) -> None:
        self.click_count += 1
        if self.open:
            self.open = False
            self.mounted = False
        else:
            self.open = True
            self._t0 = time.monotonic()

    def _maybe_mount(self) -> None:
        if not self.open or self.mount_after_ms is None:
            return
        if self._elapsed_ms() >= self.mount_after_ms:
            self.mounted = True

    @property
    def aria_expanded(self) -> str:
        return "true" if self.open else "false"


class _OpenPickerPage:
    def __init__(self, *, mount_after_ms: int) -> None:
        self.state = _ToggleMenuState(mount_after_ms=mount_after_ms)

        async def _wait_for_timeout(ms: int) -> None:
            await asyncio.sleep(max(int(ms), 0) / 1000.0)

        self.wait_for_timeout = AsyncMock(side_effect=_wait_for_timeout)
        self.keyboard = MagicMock()
        self.keyboard.press = AsyncMock()

    async def evaluate(self, script: str, _arg: object | None = None) -> object:
        if "menuitemradio" in script and "menu_count" not in script:
            self.state._maybe_mount()
            return ["Fable 5.2", "Opus 5"] if self.state.mounted else []
        if "menu_count" in script:
            self.state._maybe_mount()
            return {
                "menu_count": 1 if self.state.mounted else 0,
                "menuitemradio_count": 2 if self.state.mounted else 0,
                "visibility_state": "visible",
                "has_focus": True,
                "page_url": "https://claude.ai/new",
            }
        return []

    def locator(self, sel: str):
        loc = MagicMock()
        page = self
        if 'data-testid="model-selector-dropdown"' in sel:
            loc.count = AsyncMock(return_value=1)

            async def _click(**_kwargs: object) -> None:
                page.state.click()

            btn = MagicMock()
            btn.click = AsyncMock(side_effect=_click)
            btn.get_attribute = AsyncMock(
                side_effect=lambda name: (
                    page.state.aria_expanded if name == "aria-expanded" else None
                )
            )
            loc.first = btn
        else:
            loc.count = AsyncMock(return_value=0)
        return loc


@pytest.mark.parametrize("mount_after_ms", [300, 600, 1200, 2500])
@pytest.mark.asyncio
async def test_open_picker_one_click_survives_mount_delay(mount_after_ms: int) -> None:
    page = _OpenPickerPage(mount_after_ms=mount_after_ms)
    poll = await _open_picker(page)
    assert poll.ok is True
    assert page.state.click_count == 1
    assert await list_picker_radios(page) == ["Fable 5.2", "Opus 5"]
    assert poll.elapsed_ms <= PICKER_STEP_DEADLINE_MS


@pytest.mark.asyncio
async def test_open_toggle_click_while_open_would_fail_without_guard() -> None:
    """Direct double-click closes; ``open_toggle_step`` must keep clicks at 1."""

    state = _ToggleMenuState(mount_after_ms=400)
    page = MagicMock()
    page.wait_for_timeout = AsyncMock()

    async def is_ready() -> bool:
        state._maybe_mount()
        return state.mounted

    async def is_open() -> bool:
        return state.open or state.mounted

    async def is_closed() -> bool:
        return not state.open

    async def click() -> None:
        state.click()

    poll = await open_toggle_step(
        page,
        is_ready=is_ready,
        is_open=is_open,
        is_closed=is_closed,
        click=click,
        interval_ms=50,
    )
    assert poll.ok is True
    assert state.click_count == 1


@pytest.mark.parametrize("mount_after_ms", [300, 600, 1200, 2500])
@pytest.mark.asyncio
async def test_expand_more_models_one_click_mount_delay(mount_after_ms: int) -> None:
    page = MagicMock()

    async def _wto(ms: int) -> None:
        await asyncio.sleep(max(int(ms), 0) / 1000.0)

    page.wait_for_timeout = AsyncMock(side_effect=_wto)
    state = _ToggleMenuState(mount_after_ms=mount_after_ms)

    async def radios(_page: object) -> list[str]:
        state._maybe_mount()
        extra = ["Fable 5.2"] if state.mounted else []
        return ["A", "B", *extra]

    more = MagicMock()
    more.count = AsyncMock(return_value=1)

    async def _more_click(**_k: object) -> None:
        state.click()

    more.first = MagicMock()
    more.first.click = AsyncMock(side_effect=_more_click)
    more.first.get_attribute = AsyncMock(
        side_effect=lambda n: state.aria_expanded if n == "aria-expanded" else None
    )
    menuitem_loc = MagicMock()
    menuitem_loc.filter.return_value = more
    page.locator = MagicMock(
        side_effect=lambda sel: menuitem_loc if "[role=menuitem]" in sel else more
    )

    with patch(
        "claude_bundles.chat_model_select.list_picker_radios", side_effect=radios
    ):
        poll = await _expand_more_models(page)
    assert poll.ok is True
    assert state.click_count == 1


@pytest.mark.parametrize("mount_after_ms", [300, 600, 1200, 2500])
@pytest.mark.asyncio
async def test_code_surface_menu_open_one_click_mount_delay(
    mount_after_ms: int,
) -> None:
    state = _ToggleMenuState(mount_after_ms=mount_after_ms)
    page = MagicMock()

    async def _wto(ms: int) -> None:
        await asyncio.sleep(max(int(ms), 0) / 1000.0)

    page.wait_for_timeout = AsyncMock(side_effect=_wto)
    btn = MagicMock()
    btn.count = AsyncMock(return_value=1)

    async def _btn_click(**_k: object) -> None:
        state.click()

    btn.first = MagicMock()
    btn.first.click = AsyncMock(side_effect=_btn_click)
    btn.first.get_attribute = AsyncMock(
        side_effect=lambda n: state.aria_expanded if n == "aria-expanded" else None
    )
    menu = MagicMock()

    async def menu_count() -> int:
        state._maybe_mount()
        return 1 if state.mounted else 0

    menu.count = AsyncMock(side_effect=menu_count)

    def locator(sel: str):
        if sel == '[role="menu"]':
            return menu
        if "Model" in sel:
            return btn
        return MagicMock(count=AsyncMock(return_value=0))

    page.locator = MagicMock(side_effect=locator)

    ok, poll = await _open_code_surface_model_menu(page)
    assert ok is True
    assert state.click_count == 1


@pytest.mark.parametrize("mount_after_ms", [300, 600, 1200, 2500])
@pytest.mark.asyncio
async def test_effort_flyout_open_one_click_mount_delay(mount_after_ms: int) -> None:
    state = _ToggleMenuState(mount_after_ms=mount_after_ms)
    page = MagicMock()

    async def _wto(ms: int) -> None:
        await asyncio.sleep(max(int(ms), 0) / 1000.0)

    page.wait_for_timeout = AsyncMock(side_effect=_wto)
    trigger = MagicMock()

    async def _tr_click(**_k: object) -> None:
        state.click()

    trigger.count = AsyncMock(return_value=1)
    trigger.first = MagicMock()
    trigger.first.hover = AsyncMock()
    trigger.first.click = AsyncMock(side_effect=_tr_click)
    trigger.first.get_attribute = AsyncMock(
        side_effect=lambda n: state.aria_expanded if n == "aria-expanded" else None
    )

    async def any_radio(_page: object) -> bool:
        state._maybe_mount()
        return state.mounted

    with patch.object(cme, "_any_effort_radio_visible", side_effect=any_radio):
        via = await cme._open_effort_flyout(page, trigger)
    assert via in {"click", "hover"}
    assert state.click_count <= 1


@pytest.mark.asyncio
async def test_detached_trigger_fails_within_deadline_plus_buffer() -> None:
    page = MagicMock()
    page.wait_for_timeout = AsyncMock()
    btn = MagicMock()
    btn.count = AsyncMock(return_value=1)
    btn.first = MagicMock()
    btn.first.click = AsyncMock(side_effect=RuntimeError("detached"))
    btn.first.get_attribute = AsyncMock(return_value="false")
    page.locator = MagicMock(return_value=btn)

    t0 = time.monotonic()
    poll = await _open_picker(page)
    elapsed = (time.monotonic() - t0) * 1000
    assert poll.ok is False
    assert elapsed <= PICKER_STEP_DEADLINE_MS + 1500
    assert poll.last_error


@pytest.mark.asyncio
async def test_attach_picker_failure_preserves_step_on_evidence_errors() -> None:
    page = MagicMock()
    page.evaluate = AsyncMock(side_effect=RuntimeError("dom_broken"))
    page.locator = MagicMock(return_value=MagicMock(count=AsyncMock(return_value=0)))

    body = {"ok": False, "step": "model_not_in_ui", "requested": "fable-5.2"}
    out = await _attach_picker_failure(page, body, None)
    assert out["step"] == "model_not_in_ui"
    assert out.get("evidence_errors")


@pytest.mark.asyncio
async def test_collect_evidence_chip_raises_still_lists_error() -> None:
    page = MagicMock()
    page.evaluate = AsyncMock(
        return_value={
            "menu_count": 0,
            "menuitemradio_count": 0,
            "visibility_state": "visible",
            "has_focus": True,
            "page_url": "x",
        }
    )
    page.locator = MagicMock(return_value=MagicMock(count=AsyncMock(return_value=0)))
    with patch(
        "claude_bundles.chat_model_select.current_model_label",
        new=AsyncMock(side_effect=RuntimeError("chip_gone")),
    ):
        ev = await collect_chat_picker_failure_evidence(page)
    assert any("chip_label" in e for e in ev.get("evidence_errors", []))


@pytest.mark.asyncio
async def test_poll_step_slow_mount_succeeds_within_deadline() -> None:
    page = _OpenPickerPage(mount_after_ms=300)
    page.state.open = True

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
    assert await list_picker_radios(page)


@pytest.mark.asyncio
async def test_open_picker_never_mounts_returns_empty_radios() -> None:
    page = _OpenPickerPage(mount_after_ms=999_999)
    poll = await _open_picker(page)
    assert poll.ok is False
    assert await list_picker_radios(page) == []


@pytest.mark.asyncio
async def test_select_from_ui_model_not_in_ui_includes_evidence() -> None:
    page = _OpenPickerPage(mount_after_ms=None)
    page.state.mounted = False
    page.state.open = False

    with pytest.MonkeyPatch.context() as mp:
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
    assert "chip_label" in result
