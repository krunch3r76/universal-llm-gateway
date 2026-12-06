"""Hermetic tests for effort submenu + qualified-radio recovery (a:31011 / a:30693)."""

from __future__ import annotations

import re
from unittest.mock import AsyncMock, patch

import pytest

from claude_bundles.chat_model_effort import (
    _EFFORT_ROW,
    _apply_effort,
    _effort_after_click,
    _effort_option_pattern,
    _effort_trigger,
    _recover_effort_via_qualified_radio,
    set_effort,
)
from claude_bundles.chat_model_select import _open_picker, select_from_ui


class _StaticLoc:
    """Minimal locator stub: fixed or scripted ``count()``, no ``filter()``."""

    def __init__(self, count_value: int = 0, count_side_effect=None) -> None:
        if count_side_effect is not None:
            self.count = AsyncMock(side_effect=count_side_effect)
        else:
            self.count = AsyncMock(return_value=count_value)
        self.first = self
        self.click = AsyncMock()
        self.hover = AsyncMock()


class _MenuitemLocator:
    """``page.locator("[role=menuitem]")`` stub — only ``.filter()`` matters."""

    def __init__(self, filtered: _StaticLoc) -> None:
        self._filtered = filtered

    def filter(self, has_text=None, **_kwargs):  # noqa: ANN001 — mirrors Playwright
        return self._filtered


class _CountLoc:
    def __init__(self, n: int = 0) -> None:
        self._n = n
        self.first = self
        self.click = AsyncMock()
        self.hover = AsyncMock()
        self._filters: dict[str, _CountLoc] = {}

    async def count(self) -> int:
        return self._n

    async def get_attribute(self, name: str) -> str | None:
        if name == "aria-expanded":
            return "false"
        return None

    def filter(self, has_text=None, **_kwargs):
        pat = getattr(has_text, "pattern", str(has_text or ""))
        cached = self._filters.get(pat)
        if cached is not None:
            return cached
        n = 1 if re.search(r"Effort|Max", pat, re.I) else 0
        child = _CountLoc(n)
        self._filters[pat] = child
        return child


@pytest.mark.offline
@pytest.mark.asyncio
async def test_high_to_max_recovers_via_qualified_radio() -> None:
    page = AsyncMock()
    page.keyboard.press = AsyncMock()
    page.wait_for_timeout = AsyncMock()
    apply_miss = {
        "ok": False,
        "step": "effort_failed",
        "after": "Model: Fable 5 High",
        "effort": {"ok": False, "step": "effort_trigger_missing"},
        "matched": "Fable 5",
    }
    recover_ok = {
        "ok": True,
        "step": "recovered_via_qualified_radio",
        "effort": {
            "ok": True,
            "step": "effort_set_via_qualified_radio",
            "level": "max",
        },
        "current_model": "Model: Fable 5 Max",
        "matched": "Fable 5 Max",
        "available_models": ["Fable 5 Max"],
    }
    with (
        patch(
            "claude_bundles.chat_model_effort._apply_effort",
            new_callable=AsyncMock,
            return_value=apply_miss,
        ),
        patch(
            "claude_bundles.chat_model_effort._recover_effort_via_qualified_radio",
            new_callable=AsyncMock,
            return_value=recover_ok,
        ),
        patch(
            "claude_bundles.chat_model_select.current_model_label",
            new_callable=AsyncMock,
            return_value="Model: Fable 5 High",
        ),
    ):
        result, err = await _effort_after_click(
            page,
            requested="fable-5-max",
            effort="max",
            matched="Fable 5",
            before="Model: Fable 5 High",
            after_click="Model: Fable 5 High",
        )
    assert err is None
    assert result is not None
    assert result["step"] == "recovered_via_qualified_radio"
    assert result["ok"] is True


@pytest.mark.offline
@pytest.mark.asyncio
async def test_opus_high_to_fable_max_recovers() -> None:
    page = AsyncMock()
    page.keyboard.press = AsyncMock()
    page.wait_for_timeout = AsyncMock()
    apply_miss = {
        "ok": False,
        "step": "effort_failed",
        "after": "Model: Opus 5 High",
        "effort": {"ok": False, "step": "effort_trigger_missing"},
        "matched": "Fable 5",
    }
    recover_ok = {
        "ok": True,
        "step": "recovered_via_qualified_radio",
        "effort": {
            "ok": True,
            "step": "effort_set_via_qualified_radio",
            "level": "max",
        },
        "current_model": "Model: Fable 5 Max",
        "matched": "Fable 5 Max",
        "available_models": ["Fable 5 Max"],
    }
    with (
        patch(
            "claude_bundles.chat_model_effort._apply_effort",
            new_callable=AsyncMock,
            return_value=apply_miss,
        ),
        patch(
            "claude_bundles.chat_model_effort._recover_effort_via_qualified_radio",
            new_callable=AsyncMock,
            return_value=recover_ok,
        ),
        patch(
            "claude_bundles.chat_model_select.current_model_label",
            new_callable=AsyncMock,
            return_value="Model: Opus 5 High",
        ),
    ):
        result, err = await _effort_after_click(
            page,
            requested="fable-5-max",
            effort="max",
            matched="Fable 5",
            before="Model: Opus 5 High",
            after_click="Model: Opus 5 High",
        )
    assert err is None
    assert result is not None
    assert result["step"] == "recovered_via_qualified_radio"
    assert result["ok"] is True


@pytest.mark.offline
@pytest.mark.asyncio
async def test_attested_high_skips_submenu() -> None:
    page = AsyncMock()
    with (
        patch(
            "claude_bundles.chat_model_select.current_model_label",
            new_callable=AsyncMock,
            return_value="Model: Opus 5 High",
        ),
        patch(
            "claude_bundles.chat_model_select._open_picker",
            new_callable=AsyncMock,
        ) as open_picker,
        patch(
            "claude_bundles.chat_model_select._click_family_radio",
            new_callable=AsyncMock,
        ) as family_click,
        patch(
            "claude_bundles.chat_model_select.set_effort",
            new_callable=AsyncMock,
        ) as set_effort_mock,
    ):
        result = await select_from_ui(page, "opus-5", effort="high")
    assert result["step"] == "already_selected"
    open_picker.assert_not_awaited()
    family_click.assert_not_awaited()
    set_effort_mock.assert_not_awaited()


@pytest.mark.offline
@pytest.mark.asyncio
async def test_honest_fail_when_qualified_radio_absent() -> None:
    page = AsyncMock()
    page.keyboard.press = AsyncMock()
    page.wait_for_timeout = AsyncMock()
    apply_miss = {
        "ok": False,
        "step": "effort_failed",
        "after": "Model: Fable 5 High",
        "effort": {"ok": False, "step": "effort_trigger_missing"},
        "matched": "Fable 5",
    }
    recover_fail = {
        "ok": False,
        "step": "effort_failed",
        "after": "Model: Fable 5 High",
        "effort": {"ok": False, "step": "effort_trigger_missing"},
        "matched": "Fable 5",
        "before": "Model: Fable 5 High",
        "available_models": ["Fable 5"],
    }
    with (
        patch(
            "claude_bundles.chat_model_effort._apply_effort",
            new_callable=AsyncMock,
            return_value=apply_miss,
        ),
        patch(
            "claude_bundles.chat_model_effort._recover_effort_via_qualified_radio",
            new_callable=AsyncMock,
            return_value=recover_fail,
        ),
        patch(
            "claude_bundles.chat_model_select.current_model_label",
            new_callable=AsyncMock,
            return_value="Model: Fable 5 High",
        ),
    ):
        result, err = await _effort_after_click(
            page,
            requested="fable-5-max",
            effort="max",
            matched="Fable 5",
            before="Model: Fable 5 High",
            after_click="Model: Fable 5 High",
        )
    assert result is None
    assert err is not None
    assert err["step"] == "effort_failed"


@pytest.mark.offline
@pytest.mark.asyncio
async def test_predicted_family_click_skipped_when_effort_differs() -> None:
    page = AsyncMock()
    page.keyboard.press = AsyncMock()
    page.wait_for_timeout = AsyncMock()
    family_click = AsyncMock()
    discover = AsyncMock(return_value=("Fable 5 Max", ["Fable 5 Max"], None))
    effort_after = AsyncMock(
        return_value=({"ok": True, "step": "effort_set", "level": "max"}, None)
    )
    with (
        patch(
            "claude_bundles.chat_model_select.current_model_label",
            new_callable=AsyncMock,
            side_effect=[
                "Model: Fable 5 High",
                "Model: Fable 5 Max",
                "Model: Fable 5 Max",
            ],
        ),
        patch(
            "claude_bundles.chat_model_select._ensure_picker",
            new_callable=AsyncMock,
            return_value=True,
        ),
        patch(
            "claude_bundles.chat_model_select._open_picker",
            new_callable=AsyncMock,
        ),
        patch(
            "claude_bundles.chat_model_select._expand_more_models",
            new_callable=AsyncMock,
        ),
        patch(
            "claude_bundles.chat_model_select.list_picker_radios",
            new_callable=AsyncMock,
            return_value=["Opus 5", "Sonnet 5", "Haiku 4.5", "Fable 5"],
        ),
        patch(
            "claude_bundles.chat_model_select._click_family_radio",
            family_click,
        ),
        patch(
            "claude_bundles.chat_model_select._discover_and_click",
            discover,
        ),
        patch(
            "claude_bundles.chat_model_select._effort_after_click",
            effort_after,
        ),
    ):
        result = await select_from_ui(page, "fable-5-max", effort="max")
    family_click.assert_not_awaited()
    discover.assert_awaited()
    assert result["ok"] is True


@pytest.mark.offline
def test_set_effort_still_exported_from_select() -> None:
    from claude_bundles.chat_model_effort import set_effort as origin
    from claude_bundles.chat_model_select import set_effort as exported

    assert exported is origin


@pytest.mark.offline
@pytest.mark.asyncio
async def test_set_effort_clicks_effort_row_when_testid_absent() -> None:
    """Chat/Cowork flyout: Effort menuitem + Max label (a:31119)."""
    locs = {
        '[data-testid="effort-menu-trigger"]': _CountLoc(0),
        "[role=menuitem]": _CountLoc(0),
        '[data-testid="effort-option-max"]': _CountLoc(0),
        "[role=menuitemradio]": _CountLoc(0),
    }
    page = AsyncMock()
    page.wait_for_timeout = AsyncMock()
    page.locator = lambda sel, **_k: locs.get(sel, _CountLoc(0))
    page.get_by_role = lambda *_a, **_k: _CountLoc(0)
    result = await set_effort(page, "max")
    assert result["ok"] is True
    assert result["trigger_via"] == "menuitem"
    assert result["option_via"] == "label-radio"
    assert result["flyout_via"] == "hover"
    effort_row = locs["[role=menuitem]"].filter(has_text=_EFFORT_ROW)
    assert effort_row.hover.await_count == 1
    # Stub radios match Max by pattern even before click; skip parent click
    # so an already-open hover flyout is not toggled shut (a:31708).
    assert effort_row.click.await_count == 0


@pytest.mark.offline
@pytest.mark.asyncio
async def test_effort_trigger_retries_before_giving_up() -> None:
    """a:31333 — flyout trigger can mount a beat late; poll before failing.

    testid and ``[role=menuitem]`` text-match both stay missing throughout;
    only the ``get_by_role`` name match hits, and only on the third attempt.
    """
    testid_loc = _StaticLoc(0)
    row_loc = _StaticLoc(0)
    menuitem_locator = _MenuitemLocator(row_loc)
    named_loc = _StaticLoc(count_side_effect=[0, 0, 1])

    def _page_locator(sel, **_kwargs):
        if sel == '[data-testid="effort-menu-trigger"]':
            return testid_loc
        if sel == "[role=menuitem]":
            return menuitem_locator
        raise AssertionError(f"unexpected locator: {sel}")

    page = AsyncMock()
    page.wait_for_timeout = AsyncMock()
    page.locator = _page_locator
    page.get_by_role = lambda *_a, **_k: named_loc

    trigger, via = await _effort_trigger(page)
    assert trigger is named_loc
    assert via == "menuitem-name"
    assert named_loc.count.await_count >= 3
    assert page.wait_for_timeout.await_count >= 2


@pytest.mark.offline
@pytest.mark.asyncio
async def test_effort_trigger_gives_up_after_retries_exhausted() -> None:
    """All three lookup strategies miss on every attempt ⇒ (None, None)."""
    testid_loc = _StaticLoc(0)
    row_loc = _StaticLoc(0)
    menuitem_locator = _MenuitemLocator(row_loc)
    named_loc = _StaticLoc(0)

    def _page_locator(sel, **_kwargs):
        if sel == '[data-testid="effort-menu-trigger"]':
            return testid_loc
        if sel == "[role=menuitem]":
            return menuitem_locator
        raise AssertionError(f"unexpected locator: {sel}")

    page = AsyncMock()
    page.wait_for_timeout = AsyncMock()
    page.locator = _page_locator
    page.get_by_role = lambda *_a, **_k: named_loc

    trigger, via = await _effort_trigger(page)
    assert trigger is None
    assert via is None
    assert named_loc.count.await_count >= 3
    assert page.wait_for_timeout.await_count >= 2


@pytest.mark.offline
@pytest.mark.asyncio
async def test_apply_effort_failure_includes_candidate_census() -> None:
    """a:31333 — effort_failed dumps a full DOM census, not just available_models."""
    page = AsyncMock()
    page.keyboard.press = AsyncMock()
    page.wait_for_timeout = AsyncMock()
    candidates = [{"role": "menuitem", "text": "Effort", "aria": ""}]

    with (
        patch(
            "claude_bundles.chat_model_select._open_picker",
            new_callable=AsyncMock,
        ),
        patch(
            "claude_bundles.chat_model_effort.set_effort",
            new_callable=AsyncMock,
            return_value={"ok": False, "step": "effort_trigger_missing"},
        ),
        patch(
            "claude_bundles.chat_model_select.current_model_label",
            new_callable=AsyncMock,
            return_value="Model: Opus 5 High",
        ),
        patch(
            "claude_bundles.chat_model_effort.collect_effort_candidates",
            new_callable=AsyncMock,
            return_value=candidates,
        ) as candidates_mock,
    ):
        result = await _apply_effort(
            page, "extra", matched="Opus 5", requested="opus-5"
        )

    assert result["ok"] is False
    assert result["step"] == "effort_failed"
    assert result["candidates"] == candidates
    candidates_mock.assert_awaited_once()


@pytest.mark.offline
@pytest.mark.asyncio
async def test_open_picker_retries_until_radios_mount() -> None:
    page = AsyncMock()
    page.keyboard.press = AsyncMock()
    page.wait_for_timeout = AsyncMock()
    btn = _CountLoc(1)
    page.locator = lambda _sel, **_k: btn
    opened = {"v": False}

    async def _click(**_kwargs: object) -> None:
        opened["v"] = True

    btn.click = AsyncMock(side_effect=_click)

    async def _list_radios(_page: object) -> list[str]:
        return ["Fable 5", "Opus 5"] if opened["v"] else []

    with patch(
        "claude_bundles.chat_model_select.list_picker_radios",
        side_effect=_list_radios,
    ):
        await _open_picker(page)
    assert btn.click.await_count == 1


@pytest.mark.offline
def test_effort_option_pattern_matches_high_default_subtitle() -> None:
    """a:31534 — High radio text is ``High\\nDefault`` or ``High Default``."""
    pat = _effort_option_pattern("High")
    assert pat.search("High")
    assert pat.search("High Default")
    assert pat.search("High\nDefault")
    assert not pat.search("Extra High")
    assert not pat.search("Max")


@pytest.mark.offline
def test_effort_option_pattern_matches_max_usage_subtitle() -> None:
    """a:31708 — Max radio text is ``Max\\n1.5x or more usage``."""
    pat = _effort_option_pattern("Max")
    assert pat.search("Max")
    assert pat.search("Max 1.5x or more usage")
    assert pat.search("Max\n1.5x or more usage")
    assert not pat.search("High")
    extra = _effort_option_pattern("Extra")
    assert extra.search("Extra")
    assert extra.search("Extra High")
    assert not _effort_option_pattern("High").search("Extra High")


class _SubtitleRadio:
    """``[role=menuitemradio]`` whose filter applies the real option pattern."""

    def __init__(self, text: str, *, open_state: dict | None = None) -> None:
        self._text = text
        self._open_state = open_state
        self.click = AsyncMock()
        self.first = self
        self.hover = AsyncMock()
        self._n = 0

    def _visible(self) -> bool:
        return self._open_state is None or bool(self._open_state.get("open"))

    async def count(self) -> int:
        return self._n

    def filter(self, has_text=None, **_kwargs):
        child = _SubtitleRadio(self._text, open_state=self._open_state)
        child.click = self.click
        child.first = child
        matched = (
            has_text is not None
            and getattr(has_text, "search", None)
            and has_text.search(self._text)
        )
        child._n = 1 if matched and child._visible() else 0
        return child


class _ClickOpensTrigger:
    """Effort trigger whose click (not hover) mounts the nested flyout."""

    def __init__(self, open_state: dict) -> None:
        self._open_state = open_state
        self.first = self
        self.hover = AsyncMock()
        self.click = AsyncMock(side_effect=self._open)
        self.count = AsyncMock(return_value=1)

    async def _open(self, **_kwargs) -> None:
        self._open_state["open"] = True

    async def get_attribute(self, name: str) -> str | None:
        if name != "aria-expanded":
            return None
        return "true" if self._open_state["open"] else "false"


@pytest.mark.offline
@pytest.mark.asyncio
async def test_set_effort_high_clicks_high_default_radio() -> None:
    """a:31534 — High-after-Max flyout option is clickable without testid."""
    trigger = _StaticLoc(1)
    radios = _SubtitleRadio("High\nDefault")

    def _page_locator(sel, **_kwargs):
        if sel == '[data-testid="effort-menu-trigger"]':
            return trigger
        if sel == '[data-testid="effort-option-high"]':
            return _StaticLoc(0)
        if sel == "[role=menuitemradio]":
            return radios
        if sel == "[role=menuitem]":
            return _MenuitemLocator(_StaticLoc(0))
        return _StaticLoc(0)

    page = AsyncMock()
    page.wait_for_timeout = AsyncMock()
    page.locator = _page_locator
    page.get_by_role = lambda *_a, **_k: _StaticLoc(0)

    result = await set_effort(page, "high")
    assert result["ok"] is True
    assert result["option_via"] == "label-radio"
    assert result["flyout_via"] == "hover"
    assert radios.click.await_count == 1
    assert trigger.hover.await_count == 1
    assert trigger.click.await_count == 0


@pytest.mark.offline
@pytest.mark.asyncio
async def test_set_effort_max_clicks_usage_subtitle_radio() -> None:
    """a:31708 — Max flyout option is clickable with a usage subtitle."""
    trigger = _StaticLoc(1)
    radios = _SubtitleRadio("Max\n1.5x or more usage")

    def _page_locator(sel, **_kwargs):
        if sel == '[data-testid="effort-menu-trigger"]':
            return trigger
        if sel == '[data-testid="effort-option-max"]':
            return _StaticLoc(0)
        if sel == "[role=menuitemradio]":
            return radios
        if sel == "[role=menuitem]":
            return _MenuitemLocator(_StaticLoc(0))
        return _StaticLoc(0)

    page = AsyncMock()
    page.wait_for_timeout = AsyncMock()
    page.locator = _page_locator
    page.get_by_role = lambda *_a, **_k: _StaticLoc(0)

    result = await set_effort(page, "max")
    assert result["ok"] is True
    assert result["option_via"] == "label-radio"
    assert result["flyout_via"] == "hover"
    assert radios.click.await_count == 1
    assert trigger.click.await_count == 0


@pytest.mark.offline
@pytest.mark.asyncio
async def test_set_effort_clicks_trigger_when_hover_does_not_reveal() -> None:
    """a:31708 — parent click only when hover left the flyout closed."""
    open_state = {"open": False}
    trigger = _ClickOpensTrigger(open_state)
    radios = _SubtitleRadio("Max\n1.5x or more usage", open_state=open_state)

    def _page_locator(sel, **_kwargs):
        if sel == '[data-testid="effort-menu-trigger"]':
            return trigger
        if sel.startswith('[data-testid="effort-option-'):
            return _StaticLoc(0)
        if sel == "[role=menuitemradio]":
            return radios
        if sel == "[role=menuitem]":
            return _MenuitemLocator(_StaticLoc(0))
        return _StaticLoc(0)

    page = AsyncMock()
    page.wait_for_timeout = AsyncMock()
    page.locator = _page_locator
    page.get_by_role = lambda *_a, **_k: _StaticLoc(0)

    result = await set_effort(page, "max")
    assert result["ok"] is True
    assert result["flyout_via"] == "click"
    assert trigger.hover.await_count == 2
    assert trigger.click.await_count == 1
    assert radios.click.await_count == 1


@pytest.mark.offline
@pytest.mark.asyncio
async def test_recover_failure_keeps_option_missing_and_candidates() -> None:
    """a:31534 — recover must not relabel option-miss as trigger-miss."""
    page = AsyncMock()
    page.keyboard.press = AsyncMock()
    page.wait_for_timeout = AsyncMock()
    candidates = [{"role": "menuitemradio", "text": "High\nDefault"}]
    inner = {
        "ok": False,
        "step": "effort_option_missing",
        "testid": "effort-option-high",
    }
    with (
        patch(
            "claude_bundles.chat_model_select._open_picker",
            new_callable=AsyncMock,
        ),
        patch(
            "claude_bundles.chat_model_select.list_picker_radios",
            new_callable=AsyncMock,
            return_value=["Opus 5", "Fable 5"],
        ),
        patch(
            "claude_bundles.chat_model_select.current_model_label",
            new_callable=AsyncMock,
            return_value="Model: Opus 5 · Max",
        ),
        patch(
            "claude_bundles.chat_model_effort.collect_effort_candidates",
            new_callable=AsyncMock,
            return_value=candidates,
        ),
    ):
        result = await _recover_effort_via_qualified_radio(
            page,
            family="opus-5",
            effort="high",
            requested="opus-5",
            before="Model: Fable 5 · High",
            matched="Opus 5For complex tasks",
            inner_effort=inner,
        )
    assert result["ok"] is False
    assert result["effort"]["step"] == "effort_option_missing"
    assert result["candidates"] == candidates
    assert result["available_models"] == ["Opus 5", "Fable 5"]


@pytest.mark.offline
@pytest.mark.asyncio
async def test_effort_after_click_recover_miss_preserves_inner_dump() -> None:
    """Recover envelope must keep applied inner step + candidates (a:31534)."""
    page = AsyncMock()
    page.keyboard.press = AsyncMock()
    page.wait_for_timeout = AsyncMock()
    candidates = [{"role": "menuitemradio", "text": "High\nDefault"}]
    apply_miss = {
        "ok": False,
        "step": "effort_failed",
        "after": "Model: Opus 5 · Max",
        "effort": {"ok": False, "step": "effort_option_missing"},
        "matched": "Opus 5",
        "candidates": candidates,
    }
    recover_lie = {
        "ok": False,
        "step": "effort_failed",
        "after": "Model: Opus 5 · Max",
        "effort": {"ok": False, "step": "effort_trigger_missing"},
        "matched": "Opus 5",
        "before": "Model: Fable 5 · High",
        "available_models": ["Opus 5"],
    }
    with (
        patch(
            "claude_bundles.chat_model_effort._apply_effort",
            new_callable=AsyncMock,
            return_value=apply_miss,
        ),
        patch(
            "claude_bundles.chat_model_effort._recover_effort_via_qualified_radio",
            new_callable=AsyncMock,
            return_value=recover_lie,
        ),
        patch(
            "claude_bundles.chat_model_select.current_model_label",
            new_callable=AsyncMock,
            return_value="Model: Opus 5 · Max",
        ),
    ):
        result, err = await _effort_after_click(
            page,
            requested="opus-5",
            effort="high",
            matched="Opus 5",
            before="Model: Fable 5 · High",
            after_click="Model: Opus 5 · Max",
        )
    assert result is None
    assert err is not None
    assert err["effort"]["step"] == "effort_option_missing"
    assert err["candidates"] == candidates
