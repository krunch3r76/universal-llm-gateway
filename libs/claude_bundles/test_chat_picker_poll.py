"""Hermetic polls for chat/code model picker mount races and toggle discipline.

Fakes run on real time and are shaped like the live claude.ai DOM observed
2026-12-06: the trigger carries ``aria-expanded``, no menu node is attached
while the picker is closed, a model radio click closes the menu, and the chip
follows the click.
"""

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
    poll_step,
)
from claude_bundles.project_ask import (
    _apply_code_surface_model_picker,
    _open_code_surface_model_menu,
)

pytestmark = pytest.mark.offline

_MOUNTS_MS = [300, 600, 1200, 2500]
_CHIP_DELAYS_MS = [300, 900, 2000]
_EFFORTS = ["Low", "Medium", "High", "Extra", "Max"]


def _is_content_census(script: str) -> bool:
    """The menu-content count probe, as opposed to the evidence census."""
    return (
        '[role="menuitem"]' in script
        and ".length" in script
        and "menu_count" not in script
    )


class _Toggle:
    """A toggle menu on real time.

    A click opens it; a second click or Escape closes it. Its shell (content
    still mounting) is attached ``shell_after_ms`` after the opening click and
    its rows ``mount_after_ms`` after (``None``: never). ``attr`` is what the
    trigger attests: ``live`` follows the state, ``never`` stays "false",
    ``lag`` turns true ``lag_ms`` late, ``hang`` blocks ``hang_s`` first.
    """

    def __init__(
        self,
        *,
        mount_after_ms: int | None,
        shell_after_ms: int = 0,
        attr: str = "live",
        lag_ms: int = 0,
        hang_s: float = 3.0,
    ) -> None:
        self.mount_after_ms = mount_after_ms
        self.shell_after_ms = shell_after_ms
        self.attr = attr
        self.lag_ms = lag_ms
        self.hang_s = hang_s
        self.open = False
        self.opened_at = 0.0
        self.clicks = 0

    def _age_ms(self) -> float:
        return (time.monotonic() - self.opened_at) * 1000

    def click(self) -> None:
        self.clicks += 1
        if self.open:
            self.open = False
        else:
            self.open = True
            self.opened_at = time.monotonic()

    def escape(self) -> None:
        self.open = False

    @property
    def shell(self) -> bool:
        return self.open and self._age_ms() >= self.shell_after_ms

    @property
    def mounted(self) -> bool:
        return (
            self.open
            and self.mount_after_ms is not None
            and self._age_ms() >= self.mount_after_ms
        )

    async def get_attribute(self, name: str) -> str | None:
        if self.attr == "hang":
            await asyncio.sleep(self.hang_s)
        if name != "aria-expanded":
            return None
        if self.attr == "never":
            return "false"
        if self.attr == "lag":
            return "true" if self.open and self._age_ms() >= self.lag_ms else "false"
        return "true" if self.open else "false"


def _missing() -> MagicMock:
    loc = MagicMock()
    loc.count = AsyncMock(return_value=0)
    return loc


def _trigger(toggle: _Toggle) -> MagicMock:
    loc = MagicMock()
    loc.count = AsyncMock(return_value=1)

    async def _click(**_kwargs: object) -> None:
        toggle.click()

    loc.first = MagicMock()
    loc.first.click = AsyncMock(side_effect=_click)
    loc.first.hover = AsyncMock()
    loc.first.get_attribute = AsyncMock(side_effect=toggle.get_attribute)
    return loc


def _page(toggle: _Toggle | None = None) -> MagicMock:
    page = MagicMock()

    async def _sleep(ms: int) -> None:
        await asyncio.sleep(max(int(ms), 0) / 1000.0)

    async def _press(key: str) -> None:
        if toggle is not None and key == "Escape":
            toggle.escape()

    page.wait_for_timeout = AsyncMock(side_effect=_sleep)
    page.keyboard = MagicMock()
    page.keyboard.press = AsyncMock(side_effect=_press)
    return page


def _dropdown_page(toggle: _Toggle) -> MagicMock:
    """Site 1: chat model dropdown. Ready = radios; mounting = menu shell."""
    radios = ["Fable 5.2", "Opus 5"]
    page = _page(toggle)

    async def _evaluate(script: str, _arg: object | None = None) -> object:
        if "menu_count" in script:
            return {
                "menu_count": int(toggle.shell),
                "menuitemradio_count": len(radios) if toggle.mounted else 0,
                "visibility_state": "visible",
                "has_focus": True,
                "page_url": "https://claude.ai/new",
            }
        if _is_content_census(script):
            return int(toggle.shell) + (len(radios) if toggle.mounted else 0)
        if "menuitemradio" in script:
            return list(radios) if toggle.mounted else []
        return []

    page.evaluate = AsyncMock(side_effect=_evaluate)
    trigger = _trigger(toggle)
    page.locator = MagicMock(
        side_effect=lambda sel: (
            trigger if "model-selector-dropdown" in sel else _missing()
        )
    )
    return page


def _more_models_page(toggle: _Toggle) -> MagicMock:
    """Site 2: More models submenu under an open picker (7 nodes attached)."""
    base = ["Fable 5.2", "Opus 5.5", "Sonnet 5.5", "Haiku 5.5"]
    extra = ["Fable 5.1", "Opus 5"]
    page = _page(toggle)

    async def _evaluate(script: str, _arg: object | None = None) -> object:
        if _is_content_census(script):
            return 7 + int(toggle.shell) + (len(extra) if toggle.mounted else 0)
        if "menuitemradio" in script:
            return [*base, *(extra if toggle.mounted else [])]
        return []

    page.evaluate = AsyncMock(side_effect=_evaluate)
    menuitems = MagicMock()
    menuitems.filter.return_value = _trigger(toggle)
    page.locator = MagicMock(
        side_effect=lambda sel: menuitems if sel == "[role=menuitem]" else _missing()
    )
    return page


def _effort_flyout_page(toggle: _Toggle) -> MagicMock:
    """Site 3: chat Effort flyout under an open picker; hover reveals nothing."""
    page = _page(toggle)

    async def _evaluate(script: str, _arg: object | None = None) -> object:
        if _is_content_census(script):
            return 7 + int(toggle.shell) + (len(_EFFORTS) if toggle.mounted else 0)
        return []

    page.evaluate = AsyncMock(side_effect=_evaluate)
    return page


def _code_menu_page(toggle: _Toggle) -> MagicMock:
    """Site 4: /code model menu. Ready = a ``role=menu`` is attached.

    Mounting is modelled as rows attached before the ``role=menu`` count
    flips; the live DOM shows both in one sample.
    """
    page = _page(toggle)

    async def _evaluate(script: str, _arg: object | None = None) -> object:
        if _is_content_census(script):
            return (6 if toggle.shell else 0) + int(toggle.mounted)
        return []

    async def _menu_count() -> int:
        return int(toggle.mounted)

    page.evaluate = AsyncMock(side_effect=_evaluate)
    menu = MagicMock()
    menu.count = AsyncMock(side_effect=_menu_count)
    trigger = _trigger(toggle)

    def _locator(sel: str) -> MagicMock:
        if sel == '[role="menu"]':
            return menu
        if "Model" in sel:
            return trigger
        return _missing()

    page.locator = MagicMock(side_effect=_locator)
    return page


async def _open_site(site: str, toggle: _Toggle) -> tuple[bool, MagicMock]:
    """Run one of the four toggle sites; return ``(ok, page)``."""
    if site == "chat_dropdown":
        page = _dropdown_page(toggle)
        return (await _open_picker(page)).ok, page
    if site == "more_models":
        page = _more_models_page(toggle)
        return (await _expand_more_models(page)).ok, page
    if site == "code_menu":
        page = _code_menu_page(toggle)
        ok, _poll = await _open_code_surface_model_menu(page)
        return ok, page
    page = _effort_flyout_page(toggle)

    async def _radios(_page: object) -> bool:
        return toggle.mounted

    with patch.object(cme, "_any_effort_radio_visible", side_effect=_radios):
        via = await cme._open_effort_flyout(page, _trigger(toggle))
    return via is not None, page


_SITES = ["chat_dropdown", "more_models", "effort_flyout", "code_menu"]


@pytest.mark.parametrize("site", _SITES)
@pytest.mark.parametrize("mount_after_ms", _MOUNTS_MS)
@pytest.mark.asyncio
async def test_toggle_one_click_survives_mount_delay(
    site: str, mount_after_ms: int
) -> None:
    toggle = _Toggle(mount_after_ms=mount_after_ms)
    ok, page = await _open_site(site, toggle)
    assert ok is True
    assert toggle.clicks == 1
    assert page.keyboard.press.await_count == 0


@pytest.mark.parametrize("site", _SITES)
@pytest.mark.parametrize("attr", ["never", "lag"])
@pytest.mark.asyncio
async def test_toggle_lagging_attribute_never_escapes_mounting_menu(
    site: str, attr: str
) -> None:
    """Finding 1: the trigger says closed past 1200 ms while content mounts."""
    toggle = _Toggle(mount_after_ms=2500, shell_after_ms=100, attr=attr, lag_ms=3000)
    ok, page = await _open_site(site, toggle)
    assert ok is True
    assert toggle.clicks == 1
    assert page.keyboard.press.await_count == 0


@pytest.mark.parametrize("site", _SITES)
@pytest.mark.asyncio
async def test_toggle_hanging_get_attribute_keeps_deadline(site: str) -> None:
    """Finding 2: a trigger read that hangs 3 s costs one read timeout."""
    toggle = _Toggle(mount_after_ms=300, attr="hang")
    t0 = time.monotonic()
    ok, _page_ = await _open_site(site, toggle)
    elapsed_ms = (time.monotonic() - t0) * 1000
    assert elapsed_ms <= PICKER_STEP_DEADLINE_MS + 1000
    assert ok is True
    assert toggle.clicks == 1


@pytest.mark.asyncio
async def test_open_toggle_unknown_never_reclicks_or_recovers() -> None:
    """Finding 2: a probe that raises is unknown — no Escape, no second click."""
    from claude_bundles.chat_picker_poll import open_toggle_step

    page = _page()
    clicks = 0
    recoveries = 0

    async def is_ready() -> bool:
        return False

    async def closed() -> bool | None:
        return False

    async def broken() -> bool:
        raise RuntimeError("probe_broken")

    async def click() -> None:
        nonlocal clicks
        clicks += 1

    async def recovery() -> None:
        nonlocal recoveries
        recoveries += 1

    # Content unknown, trigger closed: the first click is allowed, no more.
    poll = await open_toggle_step(
        page,
        is_ready=is_ready,
        trigger_state=closed,
        content_present=broken,
        click=click,
        recovery_before_reclick=recovery,
        deadline_ms=2000,
    )
    assert poll.ok is False
    assert (clicks, recoveries) == (1, 0)
    assert poll.last_error == "probe_broken"
    assert poll.elapsed_ms <= 2000 + 1000

    # Both unknown: nothing is observed, so nothing is clicked.
    clicks = 0
    poll = await open_toggle_step(
        page,
        is_ready=is_ready,
        trigger_state=broken,
        content_present=broken,
        click=click,
        recovery_before_reclick=recovery,
        deadline_ms=600,
    )
    assert poll.ok is False
    assert (clicks, recoveries) == (0, 0)


@pytest.mark.asyncio
async def test_open_toggle_reclicks_after_escape_when_confirmed_closed() -> None:
    """A lost click is retried: closed on both probes, 1200 ms, Escape first."""
    from claude_bundles.chat_picker_poll import (
        PICKER_TOGGLE_RECLICK_MIN_MS,
        open_toggle_step,
    )

    page = _page()
    events: list[str] = []
    opened = False

    async def is_ready() -> bool:
        return opened

    async def trigger_state() -> bool | None:
        return opened

    async def content_present() -> bool:
        return opened

    async def click() -> None:
        nonlocal opened
        events.append("click")
        opened = len([e for e in events if e == "click"]) >= 2

    async def recovery() -> None:
        events.append("escape")

    poll = await open_toggle_step(
        page,
        is_ready=is_ready,
        trigger_state=trigger_state,
        content_present=content_present,
        click=click,
        recovery_before_reclick=recovery,
    )
    assert poll.ok is True
    assert events == ["click", "escape", "click"]
    assert poll.elapsed_ms >= PICKER_TOGGLE_RECLICK_MIN_MS


@pytest.mark.asyncio
async def test_close_menus_step_polls_until_content_is_gone() -> None:
    from claude_bundles.chat_picker_poll import close_menus_step

    page = _page()
    closed_at: list[float] = []

    async def _press(_key: str) -> None:
        closed_at.append(time.monotonic())

    async def _evaluate(_script: str) -> int:
        if not closed_at:
            return 7
        return 0 if (time.monotonic() - closed_at[0]) * 1000 >= 300 else 7

    page.keyboard.press = AsyncMock(side_effect=_press)
    page.evaluate = AsyncMock(side_effect=_evaluate)
    poll = await close_menus_step(page)
    assert poll.ok is True
    assert 250 <= poll.elapsed_ms < 1500

    assert poll.act_clicks <= 3

    # Nothing open: one read, no wait.
    idle = _page()
    idle.evaluate = AsyncMock(return_value=0)
    poll = await close_menus_step(idle)
    assert poll.ok is True
    assert poll.attempts == 1
    assert idle.wait_for_timeout.await_count == 0


@pytest.mark.asyncio
async def test_close_menus_step_sends_one_escape_per_menu_level() -> None:
    """Live 2026-12-06: with a submenu open the first Escape closes only it."""
    from claude_bundles.chat_picker_poll import close_menus_step

    page = _page()
    levels = [7, 10]  # main menu, then the submenu on top

    async def _press(_key: str) -> None:
        if levels:
            levels.pop()

    page.keyboard.press = AsyncMock(side_effect=_press)
    page.evaluate = AsyncMock(side_effect=lambda _script: sum(levels))
    poll = await close_menus_step(page)
    assert poll.ok is True
    assert poll.act_clicks == 2
    assert poll.elapsed_ms < 1000


@pytest.mark.asyncio
async def test_expand_more_models_already_expanded_is_ok_without_click() -> None:
    """Finding 4: an expanded More models row is success, not a 4 s failure."""
    toggle = _Toggle(mount_after_ms=0)
    toggle.open = True
    toggle.opened_at = time.monotonic() - 10
    page = _more_models_page(toggle)
    t0 = time.monotonic()
    poll = await _expand_more_models(page)
    assert poll.ok is True
    assert toggle.clicks == 0
    assert (time.monotonic() - t0) * 1000 < 1000


@pytest.mark.asyncio
async def test_effort_failure_reports_real_poll_stats() -> None:
    """Finding 4: ``effort_trigger_missing`` carries the poll's own numbers."""
    page = _page()
    page.locator = MagicMock(side_effect=lambda _sel: _missing())
    menuitems = MagicMock()
    menuitems.filter.return_value = _missing()
    page.locator = MagicMock(
        side_effect=lambda sel: menuitems if sel == "[role=menuitem]" else _missing()
    )
    page.get_by_role = MagicMock(return_value=_missing())
    page.evaluate = AsyncMock(return_value=0)
    with patch.object(cme, "PICKER_STEP_DEADLINE_MS", 600):
        result = await cme.set_effort(page, "high")
    assert result["ok"] is False
    assert result["step"] == "effort_trigger_missing"
    assert result["attempts"] >= 2
    assert 600 <= result["elapsed_ms"] < 600 + 1000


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
    toggle = _Toggle(mount_after_ms=300)
    toggle.click()
    page = _dropdown_page(toggle)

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
async def test_poll_step_hanging_ready_ends_at_deadline_plus_one_read() -> None:
    page = _page()

    async def ready() -> bool:
        await asyncio.sleep(30)
        return True

    t0 = time.monotonic()
    result = await poll_step(page, ready=ready, act=None, max_acts=0, deadline_ms=500)
    assert result.ok is False
    assert (time.monotonic() - t0) * 1000 <= 500 + 1000
    assert result.last_error


@pytest.mark.asyncio
async def test_open_picker_never_mounts_returns_empty_radios() -> None:
    toggle = _Toggle(mount_after_ms=None)
    page = _dropdown_page(toggle)
    poll = await _open_picker(page)
    assert poll.ok is False
    assert toggle.clicks == 1
    assert page.keyboard.press.await_count == 0
    assert await list_picker_radios(page) == []


@pytest.mark.asyncio
async def test_select_from_ui_model_not_in_ui_includes_evidence() -> None:
    page = _dropdown_page(_Toggle(mount_after_ms=None))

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


class _PickerDom:
    """Chat or /code picker on real time, shaped like the live DOM.

    Main menu: four model radios plus the Effort and More models rows. A model
    radio click closes the menu and the chip names that model
    ``model_delay_ms`` later. An effort radio click leaves the menu open and
    the chip shows that effort ``effort_delay_ms`` later (``None``: never).
    ``early_escapes`` counts Escape presses while a chip update is pending.
    """

    models = ["Opus 5.5", "Fable 5.2", "Sonnet 5.5", "Haiku 5.5"]

    def __init__(
        self,
        *,
        surface: str,
        family: str,
        effort: str,
        model_delay_ms: int | None = 0,
        effort_delay_ms: int | None = 0,
    ) -> None:
        self.surface = surface
        self.family = family
        self.effort = effort
        self.model_delay_ms = model_delay_ms
        self.effort_delay_ms = effort_delay_ms
        self.menu_open = False
        self.flyout_open = False
        self.pending: tuple[float, str, str] | None = None
        self.early_escapes = 0
        self.escapes = 0
        self.page = self._build_page()

    # -- state -------------------------------------------------------------
    def label(self) -> str:
        if self.pending is not None and time.monotonic() >= self.pending[0]:
            _due, self.family, self.effort = self.pending
            self.pending = None
        return f"Model: {self.family} {self.effort}"

    def _schedule(self, family: str, effort: str, delay_ms: int | None) -> None:
        self.label()
        due = float("inf") if delay_ms is None else time.monotonic() + delay_ms / 1000
        self.pending = (due, family, effort)

    def _pick_model(self, index: int) -> bool:
        if not self.menu_open or not 0 <= index < len(self.models):
            return False
        self.menu_open = self.flyout_open = False
        self._schedule(self.models[index], self.effort, self.model_delay_ms)
        return True

    def _click_radio(self, target: dict) -> bool:
        """Click script: the radio at ``index`` only if it still has the label."""
        index = target["index"]
        if not self.menu_open or not 0 <= index < len(self.models):
            return False
        name = self.models[index]
        if target["own"] != name or target["full"] != name:
            return False
        return self._pick_model(index)

    def _pick_effort(self, effort: str) -> None:
        self._schedule(self.family, effort, self.effort_delay_ms)

    def _escape(self) -> None:
        self.escapes += 1
        self.label()
        if self.pending is not None:
            self.early_escapes += 1
        # Live: one Escape closes one menu level.
        if self.flyout_open:
            self.flyout_open = False
        else:
            self.menu_open = False

    def _content_count(self) -> int:
        count = 1 + len(self.models) + 2 if self.menu_open else 0
        return count + (1 + len(_EFFORTS) if self.flyout_open else 0)

    # -- locators ----------------------------------------------------------
    def _loc(self, count, *, click=None, hover=None, attrs=None) -> MagicMock:
        loc = MagicMock()
        loc.count = AsyncMock(side_effect=lambda: int(count()))

        async def _click(**_kwargs: object) -> None:
            if click is not None:
                click()

        async def _hover(**_kwargs: object) -> None:
            if hover is not None:
                hover()

        async def _attr(name: str) -> str | None:
            return (attrs or (lambda _n: None))(name)

        loc.first = MagicMock()
        loc.first.click = AsyncMock(side_effect=_click)
        loc.first.hover = AsyncMock(side_effect=_hover)
        loc.first.get_attribute = AsyncMock(side_effect=_attr)
        loc.first.inner_text = AsyncMock(return_value="")
        return loc

    def _model_button(self) -> MagicMock:
        def _toggle() -> None:
            self.menu_open = not self.menu_open
            self.flyout_open = False

        def _attrs(name: str) -> str | None:
            if name == "aria-label":
                return self.label()
            if name == "aria-expanded":
                return "true" if self.menu_open else "false"
            return None

        return self._loc(lambda: 1, click=_toggle, attrs=_attrs)

    def _effort_row(self) -> MagicMock:
        def _open() -> None:
            self.flyout_open = self.menu_open

        def _attrs(name: str) -> str | None:
            if name == "aria-expanded":
                return "true" if self.flyout_open else "false"
            return None

        # Live /code (2026-12-06): the Effort submenu opens on hover only.
        click = None if self.surface == "code" else _open
        return self._loc(lambda: self.menu_open, click=click, hover=_open, attrs=_attrs)

    def _effort_option(self, matches) -> MagicMock:
        def _hits() -> list[str]:
            return [e for e in _EFFORTS if matches(e)] if self.flyout_open else []

        return self._loc(
            lambda: len(_hits()), click=lambda: self._pick_effort(_hits()[0])
        )

    def _build_page(self) -> MagicMock:
        page = _page()

        async def _press(key: str) -> None:
            if key == "Escape":
                self._escape()

        page.keyboard.press = AsyncMock(side_effect=_press)

        async def _evaluate(script: str, arg: object | None = None) -> object:
            if isinstance(arg, str):
                # /code effort rung click by visible text in the submenu.
                if not self.flyout_open:
                    return {"clicked": False, "options": []}
                hits = [e for e in _EFFORTS if e.lower() == arg.strip().lower()]
                if hits:
                    self._pick_effort(hits[0])
                return {"clicked": bool(hits), "options": list(_EFFORTS)}
            if isinstance(arg, dict):
                return self._click_radio(arg)
            if isinstance(arg, int):
                # Legacy click-by-index script (no label check).
                return self._pick_model(arg)
            if "menu_count" in script:
                return {
                    "menu_count": int(self.menu_open) + int(self.flyout_open),
                    "menuitemradio_count": len(self.models) if self.menu_open else 0,
                    "visibility_state": "visible",
                    "has_focus": True,
                    "page_url": f"https://claude.ai/{self.surface}",
                }
            if _is_content_census(script):
                return self._content_count()
            if not self.menu_open:
                return []
            if "ownLabel" in script:
                return [{"own": name, "full": name} for name in self.models]
            return list(self.models)

        page.evaluate = AsyncMock(side_effect=_evaluate)
        button = self._model_button()

        def _locator(sel: str) -> MagicMock:
            if "model-selector-dropdown" in sel and self.surface == "new":
                return button
            if 'aria-label*="Model"' in sel and self.surface == "code":
                return button
            if sel == '[role="menu"]':
                return self._loc(lambda: int(self.menu_open) + int(self.flyout_open))
            if sel == "[role=menuitem]":
                rows = MagicMock()
                rows.filter.side_effect = lambda has_text=None, **_k: (
                    self._effort_row() if has_text.search("Effort") else _missing()
                )
                return rows
            if sel == "[role=menuitemradio]":
                radios = MagicMock()
                radios.filter.side_effect = lambda has_text=None, **_k: (
                    self._effort_option(lambda e: bool(has_text.search(e)))
                )
                return radios
            return _missing()

        def _get_by_role(role: str, name: object = None, **_k: object) -> MagicMock:
            if self.surface != "code" or not isinstance(name, str):
                return _missing()
            if role == "menuitem" and name == "Effort":
                return self._effort_row()
            if role == "menuitemradio":
                return self._effort_option(lambda e: e == name)
            return _missing()

        page.locator = MagicMock(side_effect=_locator)
        page.get_by_role = MagicMock(side_effect=_get_by_role)
        return page


def _assert_failure_evidence(result: dict) -> None:
    assert result["ok"] is False
    assert result["elapsed_ms"] >= PICKER_STEP_DEADLINE_MS - 200
    assert result["attempts"] >= 2
    assert "chip_label" in result
    assert "menu_count" in result


@pytest.mark.parametrize("delay_ms", _CHIP_DELAYS_MS)
@pytest.mark.asyncio
async def test_chat_model_select_waits_for_chip(delay_ms: int) -> None:
    """Finding 3: the chip names the model ``delay_ms`` after the radio click."""
    dom = _PickerDom(
        surface="new", family="Opus 5.5", effort="High", model_delay_ms=delay_ms
    )
    result = await select_from_ui(dom.page, "sonnet-5.5", effort=None)
    assert result["ok"] is True
    assert result["current_model"] == "Model: Sonnet 5.5 High"
    assert dom.early_escapes == 0


@pytest.mark.asyncio
async def test_chat_model_select_chip_never_updates_is_select_no_attest() -> None:
    dom = _PickerDom(
        surface="new", family="Opus 5.5", effort="High", model_delay_ms=None
    )
    result = await select_from_ui(dom.page, "sonnet-5.5", effort=None)
    assert result["step"] == "select_no_attest"
    assert result["after"] == "Model: Opus 5.5 High"
    _assert_failure_evidence(result)


@pytest.mark.parametrize("delay_ms", _CHIP_DELAYS_MS)
@pytest.mark.asyncio
async def test_chat_effort_waits_for_chip_before_closing(delay_ms: int) -> None:
    """Finding 3: the chip shows the effort ``delay_ms`` after the option click."""
    dom = _PickerDom(
        surface="new", family="Opus 5.5", effort="Medium", effort_delay_ms=delay_ms
    )
    result = await select_from_ui(dom.page, "opus-5.5", effort="high")
    assert result["ok"] is True
    assert result["current_model"] == "Model: Opus 5.5 High"
    assert result["effort"]["step"] == "effort_set"
    assert dom.early_escapes == 0


@pytest.mark.asyncio
async def test_chat_effort_chip_never_updates_is_select_no_attest() -> None:
    dom = _PickerDom(
        surface="new", family="Opus 5.5", effort="Medium", effort_delay_ms=None
    )
    result = await select_from_ui(dom.page, "opus-5.5", effort="high")
    assert result["step"] == "select_no_attest"
    assert result["after"] == "Model: Opus 5.5 Medium"
    assert result["effort"]["step"] == "effort_set"
    _assert_failure_evidence(result)


@pytest.mark.parametrize("delay_ms", _CHIP_DELAYS_MS)
@pytest.mark.asyncio
async def test_code_surface_effort_waits_for_label_before_closing(
    delay_ms: int,
) -> None:
    """Finding 3: the /code label shows the effort ``delay_ms`` after the click."""
    dom = _PickerDom(
        surface="code", family="Fable 5.2", effort="Medium", effort_delay_ms=delay_ms
    )
    result = await _apply_code_surface_model_picker(dom.page, "fable-5.2-high")
    assert result["ok"] is True
    assert result["step"] == "code_surface_model_picked"
    assert result["current_model"] == "Model: Fable 5.2 High"
    assert dom.early_escapes == 0


@pytest.mark.asyncio
async def test_code_surface_effort_label_never_updates_is_reported_not_gated() -> None:
    """The /code readback is reported, not a gate (2026-12-06 live read)."""
    dom = _PickerDom(
        surface="code", family="Fable 5.2", effort="Medium", effort_delay_ms=None
    )
    result = await _apply_code_surface_model_picker(dom.page, "fable-5.2-high")
    assert result["ok"] is True
    assert result["step"] == "code_surface_model_picked"
    assert result["readback"] == {"family": "Fable 5.2", "effort": "Medium"}
    assert result["readback_ok"] is False


@pytest.mark.asyncio
async def test_code_surface_model_label_never_updates_is_pick_unverified() -> None:
    dom = _PickerDom(
        surface="code", family="Sonnet 5.5", effort="High", model_delay_ms=None
    )
    result = await _apply_code_surface_model_picker(dom.page, "fable-5.2-high")
    assert result["step"] == "code_surface_model_pick_unverified"
    assert result["after"] == "Model: Sonnet 5.5 High"
    _assert_failure_evidence(result)


# -- B1: re-render between the radio read and the click ----------------------


@pytest.mark.asyncio
async def test_rerender_between_read_and_click_never_clicks_wrong_model() -> None:
    """B1: the rows reverse after they are read; only Sonnet may be clicked."""
    dom = _PickerDom(surface="new", family="Opus 5.5", effort="High")
    inner = dom.page.evaluate.side_effect
    flipped = {"done": False}
    picked: list[str] = []

    async def _evaluate(script: str, arg: object | None = None) -> object:
        out = await inner(script, arg)
        if (
            arg is None
            and "ownLabel" in script
            and dom.menu_open
            and not flipped["done"]
        ):
            dom.models = list(reversed(dom.models))
            flipped["done"] = True
        return out

    pick_model = dom._pick_model

    def _pick(index: int) -> bool:
        if dom.menu_open and 0 <= index < len(dom.models):
            picked.append(dom.models[index])
        return pick_model(index)

    dom._pick_model = _pick
    dom.page.evaluate = AsyncMock(side_effect=_evaluate)
    result = await select_from_ui(dom.page, "sonnet-5.5", effort=None)
    assert flipped["done"] is True
    assert picked, "no radio was clicked"
    assert all(name == "Sonnet 5.5" for name in picked), picked
    if result["ok"]:
        assert result["current_model"] == "Model: Sonnet 5.5 High"


# -- B2: a hanging chip read cannot hang the attest ---------------------------


@pytest.mark.asyncio
async def test_picker_attests_request_hanging_chip_returns_within_deadline() -> None:
    """B2: a hanging chip read is not attested, within the step deadline."""
    from claude_bundles.chat_model_select import picker_attests_request

    page = _page()
    chip = MagicMock()
    chip.count = AsyncMock(return_value=1)

    async def _hang(_name: str) -> str:
        await asyncio.sleep(30)
        return "Opus 5.5 High"

    chip.first = MagicMock()
    chip.first.get_attribute = AsyncMock(side_effect=_hang)
    chip.first.inner_text = AsyncMock(side_effect=_hang)
    page.locator = MagicMock(return_value=chip)
    start = time.monotonic()
    try:
        attested = await asyncio.wait_for(
            picker_attests_request(page, "opus-5.5"), timeout=8
        )
    except TimeoutError:
        pytest.fail("picker_attests_request hung past 8 s")
    elapsed_ms = (time.monotonic() - start) * 1000
    assert attested is False
    assert elapsed_ms < PICKER_STEP_DEADLINE_MS + 1500

    from claude_bundles.chat_model_select import picker_attest_poll

    poll = await picker_attest_poll(page, "opus-5.5", deadline_ms=500)
    assert poll.ok is False
    assert str(poll.poll.last_error).startswith("picker_timeout:")


# -- B3: every chat/code picker failure path ends with menus closed -----------


async def _fail_model_not_in_ui(dom: _PickerDom) -> object:
    return await select_from_ui(dom.page, "opus-4", effort=None)


async def _fail_apply_effort(dom: _PickerDom) -> object:
    with (
        patch.object(
            cme,
            "set_effort",
            AsyncMock(return_value={"ok": False, "step": "effort_option_missing"}),
        ),
        patch.object(cme, "collect_effort_candidates", AsyncMock(return_value=[])),
    ):
        return await cme._apply_effort(
            dom.page, "high", matched="Opus 5.5", requested="opus-5.5"
        )


async def _fail_recover_envelope(dom: _PickerDom) -> object:
    with patch.object(cme, "collect_effort_candidates", AsyncMock(return_value=[])):
        return await cme._recover_effort_via_qualified_radio(
            dom.page,
            family="opus-5.5",
            effort="max",
            requested="opus-5.5-max",
            before="Model: Opus 5.5 High",
            matched=None,
        )


def _half_open_menu(dom: _PickerDom) -> AsyncMock:
    async def _open(_page: object) -> tuple[bool, PollResult]:
        dom.menu_open = True
        return False, PollResult(False, 0, 1, 1, None)

    return AsyncMock(side_effect=_open)


async def _fail_code_open(dom: _PickerDom) -> object:
    with patch(
        "claude_bundles.project_ask._open_code_surface_model_menu",
        new=_half_open_menu(dom),
    ):
        return await _apply_code_surface_model_picker(dom.page, "sonnet-5.5")


async def _fail_code_effort_open(dom: _PickerDom) -> object:
    from claude_bundles.project_ask import _code_surface_set_effort_from_menu

    with patch(
        "claude_bundles.project_ask._open_code_surface_model_menu",
        new=_half_open_menu(dom),
    ):
        return await _code_surface_set_effort_from_menu(dom.page, "high")


@pytest.mark.parametrize(
    ("surface", "fail"),
    [
        ("new", _fail_model_not_in_ui),
        ("new", _fail_apply_effort),
        ("new", _fail_recover_envelope),
        ("code", _fail_code_open),
        ("code", _fail_code_effort_open),
    ],
    ids=[
        "model_not_in_ui",
        "apply_effort_failed",
        "recover_envelope",
        "code_open_failed",
        "code_effort_open_failed",
    ],
)
@pytest.mark.asyncio
async def test_picker_failure_paths_end_with_menus_closed(surface, fail) -> None:
    """B3: a failure return leaves no menu open and says it closed it."""
    dom = _PickerDom(surface=surface, family="Opus 5.5", effort="High")
    result = await fail(dom)
    if isinstance(result, dict):
        assert result["ok"] is False
        assert result["menu_closed"] is True
    else:
        assert result[0] is False
    assert dom.menu_open is False
    assert dom.flyout_open is False


# -- B1: failure returns that close menus also report whether they closed -----

_CLOSE_ERROR = "menu_still_open"


def _fake_close(close_ok: bool) -> AsyncMock:
    """``close_menus_step`` that reports ``close_ok`` (with an error on False)."""

    async def _close(_page: object, **_kw: object) -> PollResult:
        return PollResult(close_ok, 0, 1, 1, None if close_ok else _CLOSE_ERROR)

    return AsyncMock(side_effect=_close)


def _label(ok: bool, label: str) -> object:
    from claude_bundles.chat_picker_poll import LabelPoll

    return LabelPoll(ok, label, PollResult(ok, 0, 1, 0, None))


def _code_patches(
    close: AsyncMock,
    *,
    rows: list[str],
    labels: list[object],
    opens: list[tuple[bool, PollResult]] | None = None,
    set_effort: AsyncMock | None = None,
) -> list[object]:
    ok_poll = PollResult(True, 0, 1, 1, None)
    menu_rows = [{"own": name, "full": name} for name in rows]
    patches = [
        patch("claude_bundles.chat_picker_poll.close_menus_step", new=close),
        patch("claude_bundles.project_ask.close_menus_step", new=close),
        patch(
            "claude_bundles.project_ask._code_surface_chip",
            new=AsyncMock(return_value=""),
        ),
        patch(
            "claude_bundles.project_ask._open_code_surface_model_menu",
            new=AsyncMock(side_effect=opens or [(True, ok_poll)]),
        ),
        patch(
            "claude_bundles.project_ask._code_surface_menu_radio_rows",
            new=AsyncMock(return_value=menu_rows),
        ),
        patch(
            "claude_bundles.project_ask.click_radio_by_identity",
            new=AsyncMock(return_value=(menu_rows[0], ok_poll)),
        ),
        patch(
            "claude_bundles.project_ask.poll_label",
            new=AsyncMock(side_effect=labels),
        ),
        patch(
            "claude_bundles.project_ask._read_code_surface_model_label",
            new=AsyncMock(return_value=""),
        ),
        patch(
            "claude_bundles.project_ask.locator_trigger_evidence",
            new=AsyncMock(return_value={}),
        ),
        patch(
            "claude_bundles.project_ask.build_step_failure_evidence",
            new=AsyncMock(return_value={}),
        ),
    ]
    if set_effort is not None:
        patches.append(
            patch(
                "claude_bundles.project_ask._code_surface_set_effort_from_menu",
                new=set_effort,
            )
        )
    return patches


async def _run_code(patches: list[object], requested: str) -> dict:
    from contextlib import ExitStack

    with ExitStack() as stack:
        for item in patches:
            stack.enter_context(item)
        return await _apply_code_surface_model_picker(_page(), requested)


async def _b1_code_not_in_menu(close: AsyncMock) -> dict:
    return await _run_code(
        _code_patches(close, rows=["Opus 4"], labels=[]), "sonnet-5.5-medium"
    )


async def _b1_code_pick_unverified(close: AsyncMock) -> dict:
    return await _run_code(
        _code_patches(
            close,
            rows=["Sonnet 5.5"],
            labels=[_label(False, "Model: Opus 4 Medium")],
        ),
        "sonnet-5.5-medium",
    )


async def _b1_code_effort_menu_failed(close: AsyncMock) -> dict:
    ok_poll = PollResult(True, 0, 1, 1, None)
    # Outer open succeeds; the effort step's own open fails, then it closes.
    return await _run_code(
        _code_patches(
            close,
            rows=["Sonnet 5.5"],
            labels=[_label(True, "Model: Sonnet 5.5 High")],
            opens=[(True, ok_poll), (False, PollResult(False, 0, 1, 1, None))],
        ),
        "sonnet-5.5-medium",
    )


async def _b1_code_verdict_unverified(close: AsyncMock) -> dict:
    # Mechanical pick and effort succeed; the final readback is unreadable.
    return await _run_code(
        _code_patches(
            close,
            rows=["Sonnet 5.5"],
            labels=[
                _label(True, "Model: Sonnet 5.5 High"),
                _label(False, ""),
            ],
            set_effort=AsyncMock(return_value=(True, None)),
        ),
        "sonnet-5.5-medium",
    )


async def _b1_chat_effort_settle(close: AsyncMock) -> dict:
    with (
        patch("claude_bundles.chat_picker_poll.close_menus_step", new=close),
        patch.object(cme, "close_menus_step", new=close),
        patch(
            "claude_bundles.chat_model_select._open_picker",
            new=AsyncMock(return_value=PollResult(True, 0, 1, 1, None)),
        ),
        patch.object(
            cme,
            "set_effort",
            AsyncMock(return_value={"ok": True, "step": "effort_set"}),
        ),
        patch(
            "claude_bundles.chat_model_select._settle_chip",
            new=AsyncMock(return_value=_label(False, "Model: Opus 5.5 High")),
        ),
        patch.object(
            cme,
            "collect_chat_picker_failure_evidence",
            AsyncMock(return_value={}),
        ),
    ):
        result, err = await cme._effort_after_click(
            _page(),
            requested="opus-5.5",
            effort="max",
            matched="Opus 5.5",
            before="Model: Opus 5.5 High",
            after_click="Model: Opus 5.5 High",
        )
    assert result is None
    assert err is not None
    assert err["step"] == "select_no_attest"
    return err


@pytest.mark.parametrize("close_ok", [True, False], ids=["close_ok", "close_fails"])
@pytest.mark.parametrize(
    ("fail", "step"),
    [
        (_b1_code_not_in_menu, "code_surface_model_not_in_menu"),
        (_b1_code_pick_unverified, "code_surface_model_pick_unverified"),
        (_b1_code_effort_menu_failed, "code_surface_effort_menu_failed"),
        (_b1_code_verdict_unverified, "code_surface_model_pick_unverified"),
        (_b1_chat_effort_settle, "select_no_attest"),
    ],
    ids=[
        "code_not_in_menu",
        "code_pick_unverified",
        "code_effort_menu_failed",
        "code_verdict_unverified",
        "chat_effort_settle_not_ok",
    ],
)
@pytest.mark.asyncio
async def test_picker_failure_paths_report_menu_close_result(
    fail, step, close_ok
) -> None:
    """B1: each failure return carries the close result it got."""
    close = _fake_close(close_ok)
    result = await fail(close)
    assert result["ok"] is False
    assert result["step"] == step
    assert close.await_count >= 1
    assert result["menu_closed"] is close_ok
    if close_ok:
        assert "menu_close_error" not in result
    else:
        assert result["menu_close_error"] == _CLOSE_ERROR


@pytest.mark.parametrize("readback", ["", "unknown"], ids=["empty", "unknown"])
@pytest.mark.asyncio
async def test_code_surface_unreadable_readback_fails_pick_closed(
    readback: str,
) -> None:
    """B4: an unreadable label after a mechanical pick fails closed at the pick."""
    close = _fake_close(True)
    result = await _run_code(
        _code_patches(
            close,
            rows=["Sonnet 5.5"],
            labels=[
                _label(True, "Model: Sonnet 5.5 High"),
                _label(False, readback),
            ],
            set_effort=AsyncMock(return_value=(True, None)),
        ),
        "sonnet-5.5-medium",
    )
    assert result["ok"] is False
    assert result["step"] == "code_surface_model_pick_unverified"
    assert result["after"] == readback


@pytest.mark.asyncio
async def test_code_surface_stale_readable_label_fails_closed_at_assert() -> None:
    """B3: a readable stale label passes the pick, then fails the pre-send assert."""
    from claude_bundles.project_ask import _assert_code_surface_model_before_send

    close = _fake_close(True)
    pick = await _run_code(
        _code_patches(
            close,
            rows=["Sonnet 5.5"],
            labels=[
                _label(True, "Model: Sonnet 5.5 High"),
                _label(False, "Model: Sonnet 5.5 High"),
            ],
            set_effort=AsyncMock(return_value=(True, None)),
        ),
        "sonnet-5.5-medium",
    )
    assert pick["ok"] is True
    assert pick["readback_ok"] is False
    label = pick["current_model"]
    with pytest.raises(RuntimeError, match="model attestation mismatch"):
        _assert_code_surface_model_before_send(
            "sonnet-5.5-medium",
            {
                "step": "code_surface_page_model",
                "model_ran": label,
                "current_model": label,
            },
        )


@pytest.mark.asyncio
async def test_code_surface_matching_readback_passes_pick() -> None:
    """B4: a readable, matching label still passes the pick."""
    close = _fake_close(True)
    result = await _run_code(
        _code_patches(
            close,
            rows=["Sonnet 5.5"],
            labels=[
                _label(True, "Model: Sonnet 5.5 Medium"),
                _label(True, "Model: Sonnet 5.5 Medium"),
            ],
            set_effort=AsyncMock(return_value=(True, None)),
        ),
        "sonnet-5.5-medium",
    )
    assert result["ok"] is True
    assert result["step"] == "code_surface_model_picked"
    assert result["readback_ok"] is True


@pytest.mark.asyncio
async def test_stuck_menu_at_close_deadline_reports_menu_close_error() -> None:
    """B1 check 6: the real close loop hits its deadline on a menu that never closes."""
    from claude_bundles.chat_picker_poll import close_menus_on_failure
    from claude_bundles.project_ask import _close_menus_into

    def _stuck() -> MagicMock:
        page = _page()
        page.evaluate = AsyncMock(return_value=7)
        return page

    result = await close_menus_on_failure(_stuck(), {"ok": False})
    assert result["menu_closed"] is False
    assert isinstance(result["menu_close_error"], str)
    assert result["menu_close_error"]

    close_out: dict = {}
    await _close_menus_into(_stuck(), close_out)
    assert close_out["menu_closed"] is False
    assert isinstance(close_out["menu_close_error"], str)
    assert close_out["menu_close_error"]
