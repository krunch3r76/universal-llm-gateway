"""Offline tests for the live claude.ai/code model control (2026-12-06 read).

Mocked page only: no browser, sockets or HTTP. The fake models what /code
showed: one ``[data-testid=environment-row-model]`` control whose aria-label
is ``Model: {family} {effort}``; a click opens ONE ``role=menu`` with four
text-only model radios and an ``Effort`` row; hovering ``Effort`` opens a
second ``role=menu`` (Low..Max) after ~400 ms, clicking it does not; one
Escape closes both levels.
"""

from __future__ import annotations

from unittest.mock import AsyncMock, patch

import pytest

from claude_bundles import chat_picker_poll as cpp
from claude_bundles import project_ask as pa

pytestmark = pytest.mark.offline

MODELS = ["Opus 5.5", "Fable 5.2", "Sonnet 5.5", "Haiku 5.5"]
RUNGS = ["Low", "Medium", "High", "Extra", "Max"]


class _Loc:
    def __init__(self, page: FakeCodePage, kind: str) -> None:
        self.page = page
        self.kind = kind

    @property
    def first(self) -> _Loc:
        return self

    async def count(self) -> int:
        p = self.page
        if self.kind == "testid":
            return 1 if p.has_testid else 0
        if self.kind == "fallback":
            return 1
        if self.kind == "menu":
            return p.menus
        if self.kind == "effort_row":
            return 1 if p.menus >= 1 else 0
        return 0

    async def get_attribute(self, name: str) -> str | None:
        p = self.page
        if name == "aria-label":
            if self.kind == "fallback" and p.has_testid:
                return p.decoy_label
            return f"Model: {p.family} {p.effort}"
        if name == "aria-expanded":
            return "true" if p.menus else "false"
        return None

    async def inner_text(self) -> str:
        return ""

    async def is_visible(self) -> bool:
        return True

    async def click(self, **_kw) -> None:
        p = self.page
        if self.kind in ("testid", "fallback"):
            p.model_clicks += 1
            p.menus = max(p.menus, 1)
        elif self.kind == "effort_row":
            p.effort_clicks += 1  # live: a click does NOT open the submenu

    async def hover(self, **_kw) -> None:
        p = self.page
        if self.kind == "effort_row":
            p.effort_hovers += 1
            if p.hover_opens and p.menus >= 1:
                p.hover_at = p.clock_ms


class _Keyboard:
    def __init__(self, page: FakeCodePage) -> None:
        self.page = page

    async def press(self, key: str) -> None:
        p = self.page
        p.keys.append(key)
        if key == "Escape" and p.escape_closes:
            p.menus = 0  # live: one Escape closes both levels
            p.hover_at = None


class FakeCodePage:
    def __init__(
        self,
        *,
        family: str = "Fable 5.2",
        effort: str = "High",
        has_testid: bool = True,
        hover_opens: bool = True,
        escape_closes: bool = True,
    ) -> None:
        self.url = "https://claude.ai/code"
        self.family = family
        self.effort = effort
        self.has_testid = has_testid
        self.hover_opens = hover_opens
        self.escape_closes = escape_closes
        self.decoy_label = "Model picker decoy"
        self.menus = 0
        self.clock_ms = 0
        self.hover_at: int | None = None
        self.model_clicks = 0
        self.effort_clicks = 0
        self.effort_hovers = 0
        self.max_menus_seen = 0
        self.keys: list[str] = []
        self.selectors: list[str] = []
        self.keyboard = _Keyboard(self)

    def _tick(self) -> None:
        if self.hover_at is not None and self.clock_ms - self.hover_at >= 400:
            self.menus = max(self.menus, 2)
        self.max_menus_seen = max(self.max_menus_seen, self.menus)

    async def wait_for_timeout(self, ms: float) -> None:
        self.clock_ms += int(ms) or 1
        self._tick()

    def locator(self, sel: str) -> _Loc:
        self.selectors.append(sel)
        if sel == pa._CODE_SURFACE_MODEL_TESTID_SEL:
            return _Loc(self, "testid")
        if sel == pa._CODE_SURFACE_MODEL_BUTTON_SEL:
            return _Loc(self, "fallback")
        if sel == '[role="menu"]':
            return _Loc(self, "menu")
        return _Loc(self, "other")

    def get_by_role(self, role: str, name: str = "", exact: bool = False) -> _Loc:
        if role == "menuitem" and name == "Effort":
            return _Loc(self, "effort_row")
        return _Loc(self, "other")

    async def evaluate(self, script: str, arg: object | None = None) -> object:
        self._tick()
        if script == cpp._MENU_CONTENT_JS:
            # shells + rows: menu 1 has 4 radios + 3 rows; submenu 5 + 1.
            return (0, 8, 15)[self.menus]
        if script == pa._CODE_SURFACE_MENU_LIST_RADIOS_JS:
            if self.menus < 1:
                return []
            # Text only: no aria-label, so own/full are the visible text.
            return [{"own": m, "full": m} for m in MODELS]
        if script == cpp.CLICK_RADIO_IDENTITY_JS:
            assert isinstance(arg, dict)
            name = MODELS[arg["index"]]
            if arg["own"] != name or arg["full"] != name:
                return False
            self.family = name
            return True
        if script == pa._CODE_SURFACE_CLICK_EFFORT_JS:
            if self.menus < 2:
                return {"clicked": False, "options": []}
            for rung in RUNGS:
                if rung.lower() == str(arg).strip().lower():
                    self.effort = rung
                    return {"clicked": True, "options": RUNGS}
            return {"clicked": False, "options": RUNGS}
        if script == cpp._DOM_CENSUS_JS:
            return {"menu_count": self.menus, "menuitemradio_count": 0}
        return None


# --- Check 1a: one menu and four radios on open -------------------------


@pytest.mark.asyncio
async def test_open_expects_one_menu_and_four_text_radios() -> None:
    page = FakeCodePage()
    opened, poll = await pa._open_code_surface_model_menu(page)
    assert opened is True and poll.ok
    assert page.model_clicks == 1
    assert page.menus == 1  # no second menu at this point
    rows = await pa._code_surface_menu_radio_rows(page)
    assert [r["own"] for r in rows] == MODELS
    assert pa._CODE_SURFACE_MODEL_TESTID_SEL in page.selectors


@pytest.mark.asyncio
async def test_control_prefers_testid_then_falls_back_to_aria_label() -> None:
    page = FakeCodePage()
    assert await pa._code_surface_model_button_sel(page) == (
        pa._CODE_SURFACE_MODEL_TESTID_SEL
    )
    assert await pa._read_code_surface_model_label(page) == "Model: Fable 5.2 High"
    bare = FakeCodePage(has_testid=False)
    assert await pa._code_surface_model_button_sel(bare) == (
        pa._CODE_SURFACE_MODEL_BUTTON_SEL
    )
    assert await pa._read_code_surface_model_label(bare) == "Model: Fable 5.2 High"


# --- Check 1b: hover opens the submenu, a click does not ----------------


@pytest.mark.asyncio
async def test_effort_hover_opens_submenu_and_never_clicks_row() -> None:
    page = FakeCodePage(effort="Medium")
    close_out: dict = {}
    ok, _poll = await pa._code_surface_set_effort_from_menu(
        page, "high", close_out=close_out
    )
    assert ok is True
    assert page.effort_hovers >= 1
    assert page.effort_clicks == 0
    assert page.max_menus_seen == 2
    assert page.effort == "High"
    assert page.menus == 0
    assert close_out["menu_closed"] is True
    assert close_out["effort_readback"] == {"family": "Fable 5.2", "effort": "High"}


@pytest.mark.asyncio
async def test_click_only_page_fails_and_reports_close() -> None:
    """If the submenu never opens (hover not honoured), effort fails cleanly."""
    page = FakeCodePage(hover_opens=False)
    close_out: dict = {}
    ok, poll = await pa._code_surface_set_effort_from_menu(
        page, "max", close_out=close_out
    )
    assert ok is False
    assert poll is not None and not poll.ok
    assert page.effort_clicks == 0
    assert page.effort == "High"
    assert close_out["menu_closed"] is True


@pytest.mark.asyncio
async def test_failed_close_sets_menu_close_error() -> None:
    page = FakeCodePage(hover_opens=False, escape_closes=False)
    close_out: dict = {}
    ok, _poll = await pa._code_surface_set_effort_from_menu(
        page, "max", close_out=close_out
    )
    assert ok is False
    assert close_out["menu_closed"] is False
    assert close_out["menu_close_error"]


# --- Check 1c: the Extra rung resolves -----------------------------------


@pytest.mark.parametrize(
    ("requested", "rung"),
    [
        ("low", "Low"),
        ("medium", "Medium"),
        ("high", "High"),
        ("extra", "Extra"),
        ("Extra high", "Extra"),
        ("extra-high", "Extra"),
        ("xhigh", "Extra"),
        ("max", "Max"),
        ("ultracode", None),
        ("", None),
    ],
)
def test_effort_rung_mapping(requested: str, rung: str | None) -> None:
    assert pa._code_surface_effort_rung(requested) == rung
    if rung:
        assert rung in pa.CODE_SURFACE_EFFORT_RUNGS


@pytest.mark.asyncio
async def test_apply_picker_extra_rung_end_to_end() -> None:
    page = FakeCodePage()
    with patch.object(pa, "current_model_label", new=AsyncMock(return_value="")):
        result = await pa._apply_code_surface_model_picker(page, "opus-5.5-extra")
    assert result["ok"] is True, result
    assert result["step"] == "code_surface_model_picked"
    assert result["current_model"] == "Model: Opus 5.5 Extra"
    assert result["readback"] == {"family": "Opus 5.5", "effort": "Extra"}
    assert result["readback_ok"] is True
    assert page.effort_clicks == 0 and page.effort_hovers >= 1
    assert page.menus == 0


# --- Check 1d: the aria-label readback parses ----------------------------


@pytest.mark.parametrize(
    ("label", "parsed"),
    [
        ("Model: Fable 5.2 High", {"family": "Fable 5.2", "effort": "High"}),
        ("Model: Opus 5.5 Extra", {"family": "Opus 5.5", "effort": "Extra"}),
        ("Model: Sonnet 5.5 Extra High", {"family": "Sonnet 5.5", "effort": "Extra"}),
        ("Model: Haiku 5.5 max", {"family": "Haiku 5.5", "effort": "Max"}),
        ("Model: Opus 5.5", None),
        ("", None),
        (None, None),
    ],
)
def test_parse_code_surface_model_label(label, parsed) -> None:
    assert pa._parse_code_surface_model_label(label) == parsed


@pytest.mark.asyncio
async def test_readback_is_reported_not_gated() -> None:
    """A label that never shows the effort still returns ok with readback_ok False."""
    page = FakeCodePage()
    with (
        patch.object(pa, "current_model_label", new=AsyncMock(return_value="")),
        patch.object(
            pa,
            "_code_surface_set_effort_from_menu",
            new=AsyncMock(return_value=(True, None)),
        ),
    ):
        result = await pa._apply_code_surface_model_picker(page, "opus-5.5-max")
    assert result["ok"] is True
    assert result["readback"] == {"family": "Opus 5.5", "effort": "High"}
    assert result["readback_ok"] is False
