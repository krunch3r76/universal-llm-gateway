"""Hermetic tests for owned page registry (spec brg-own-page-close)."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from claude_bundles.chat_context_skills import _pick_chat_page
from claude_bundles.chat_session_hygiene import pick_chat_page
from claude_bundles.container_skills_dump import _fresh_chat, _reuse_or_open
from claude_bundles.owned_pages import (
    PlaywrightStopWrapper,
    close_owned_pages,
    new_owned_page,
)
from claude_bundles.skills_ui_panel import _pick_best_page

pytestmark = pytest.mark.offline


@pytest.fixture(autouse=True)
def _clear_owned_registry() -> None:
    from claude_bundles import owned_pages as op

    op._REGISTRY.clear()
    yield
    op._REGISTRY.clear()


class FakePage:
    def __init__(self, ctx: FakeContext, url: str = "about:blank") -> None:
        self.url = url
        self._ctx = ctx
        self._closed = False
        self._close_raises = False

    def is_closed(self) -> bool:
        return self._closed

    async def close(self) -> None:
        if self._close_raises:
            raise RuntimeError("close failed")
        self._closed = True
        if self in self._ctx.pages:
            self._ctx.pages.remove(self)

    async def bring_to_front(self) -> None:
        return None

    async def wait_for_timeout(self, _ms: int) -> None:
        return None

    async def goto(self, _url: str, **_kwargs) -> None:
        self.url = _url


class FakeContext:
    def __init__(self) -> None:
        self.pages: list[FakePage] = []

    async def new_page(self) -> FakePage:
        page = FakePage(self)
        self.pages.append(page)
        return page


def _keeper(ctx: FakeContext, url: str = "https://claude.ai/existing") -> FakePage:
    page = FakePage(ctx, url)
    ctx.pages.append(page)
    return page


async def _stop_ctx(ctx: FakeContext) -> None:
    real = AsyncMock()
    wrapper = PlaywrightStopWrapper(real, ctx)
    await wrapper.stop()
    real.stop.assert_awaited_once()


@pytest.mark.asyncio
async def test_last_page_guard_leaves_only_owned_open() -> None:
    ctx = FakeContext()
    created = await new_owned_page(ctx)
    await close_owned_pages(ctx)
    assert not created.is_closed()
    assert created in ctx.pages


@pytest.mark.asyncio
async def test_last_page_guard_keeps_an_open_page_when_earliest_owned_was_closed() -> (
    None
):
    ctx = FakeContext()
    first = await new_owned_page(ctx)
    second = await new_owned_page(ctx)
    await first.close()
    await close_owned_pages(ctx)
    assert not second.is_closed()
    assert ctx.pages == [second]


@pytest.mark.asyncio
async def test_closes_created_when_preexisting_page_present() -> None:
    ctx = FakeContext()
    keeper = _keeper(ctx)
    created = await new_owned_page(ctx)
    await close_owned_pages(ctx)
    assert created.is_closed()
    assert not keeper.is_closed()


@pytest.mark.asyncio
async def test_close_continues_after_page_close_raises() -> None:
    ctx = FakeContext()
    keeper = _keeper(ctx)
    bad = await new_owned_page(ctx)
    bad._close_raises = True
    good = await new_owned_page(ctx)
    await close_owned_pages(ctx)
    assert not keeper.is_closed()
    assert good.is_closed()


@pytest.mark.asyncio
async def test_wrapper_stop_when_pages_access_raises() -> None:
    class RaisingContext:
        def __init__(self) -> None:
            self._store: list[FakePage] = []

        async def new_page(self) -> FakePage:
            page = FakePage(self)
            self._store.append(page)
            return page

        @property
        def pages(self) -> list[FakePage]:
            raise RuntimeError("pages boom")

    ctx = RaisingContext()
    first = await new_owned_page(ctx)
    second = await new_owned_page(ctx)
    real = AsyncMock()
    await PlaywrightStopWrapper(real, ctx).stop()
    real.stop.assert_awaited_once()
    assert second.is_closed()
    assert not first.is_closed()


@pytest.mark.asyncio
async def test_stop_wrapper_still_stops_playwright_on_close_errors() -> None:
    ctx = FakeContext()
    _keeper(ctx)
    page = await new_owned_page(ctx)
    page._close_raises = True
    real = AsyncMock()
    wrapper = PlaywrightStopWrapper(real, ctx)
    await wrapper.stop()
    real.stop.assert_awaited_once()
    await wrapper.stop()
    real.stop.assert_awaited_once()


@pytest.mark.asyncio
async def test_stop_wrapper_delegates_attributes() -> None:
    real = AsyncMock()
    real.chromium = object()
    wrapper = PlaywrightStopWrapper(real, FakeContext())
    assert wrapper.chromium is real.chromium


@pytest.mark.asyncio
async def test_site_s1_pick_best_page_stop_closes_created() -> None:
    ctx = FakeContext()
    page = await _pick_best_page(ctx)  # type: ignore[arg-type]
    _keeper(ctx)
    await _stop_ctx(ctx)
    assert page.is_closed()


@pytest.mark.asyncio
async def test_site_s1_reuse_branch_leaves_existing_open() -> None:
    ctx = FakeContext()
    existing = _keeper(ctx, "https://claude.ai/plugins/yours")
    with patch(
        "claude_bundles.skills_ui_panel._skills_panel_visible",
        new=AsyncMock(return_value=True),
    ):
        picked = await _pick_best_page(ctx)  # type: ignore[arg-type]
    assert picked is existing
    await _stop_ctx(ctx)
    assert not existing.is_closed()


@pytest.mark.asyncio
async def test_site_s2_fresh_chat_stop_closes_created() -> None:
    ctx = FakeContext()
    _keeper(ctx)
    with (
        patch(
            "claude_bundles.container_skills_dump._navigate",
            new=AsyncMock(),
        ),
        patch(
            "claude_bundles.container_skills_dump._wait_composer",
            new=AsyncMock(),
        ),
    ):
        page = await _fresh_chat(ctx)  # type: ignore[arg-type]
    await _stop_ctx(ctx)
    assert page.is_closed()


@pytest.mark.asyncio
async def test_site_s2_exception_propagates_and_stop_still_closes() -> None:
    ctx = FakeContext()
    _keeper(ctx)

    async def boom(_page, _url: str) -> None:
        raise ValueError("nav failed")

    with patch(
        "claude_bundles.container_skills_dump._navigate",
        side_effect=boom,
    ):
        with pytest.raises(ValueError, match="nav failed"):
            await _fresh_chat(ctx)  # type: ignore[arg-type]
    await _stop_ctx(ctx)
    assert len(ctx.pages) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("site", ["s1", "s3", "s4", "s5"])
async def test_site_exception_between_create_and_stop_still_closes(site: str) -> None:
    ctx = FakeContext()
    keeper = FakePage(ctx, "https://example.com/other")

    async def create() -> FakePage:
        if site == "s1":
            page = await _pick_best_page(ctx)  # type: ignore[arg-type]
        elif site == "s3":
            with patch(
                "claude_bundles.container_skills_dump._navigate", new=AsyncMock()
            ):
                ctx.pages.append(keeper)
                return await _reuse_or_open(ctx, "https://claude.ai/chat/missing")  # type: ignore[arg-type]
        elif site == "s4":
            ctx.pages.append(keeper)
            return await pick_chat_page(ctx)  # type: ignore[arg-type]
        else:
            page = await _pick_chat_page(ctx, chat_url="https://claude.ai/chat/x")  # type: ignore[arg-type]
        ctx.pages.insert(0, keeper)
        return page

    real = AsyncMock()
    wrapper = PlaywrightStopWrapper(real, ctx)
    created: list[FakePage] = []
    with pytest.raises(ValueError, match="caller failed"):
        try:
            created.append(await create())
            raise ValueError("caller failed")
        finally:
            await wrapper.stop()
    assert created[0].is_closed()
    assert not keeper.is_closed()
    real.stop.assert_awaited_once()


@pytest.mark.asyncio
async def test_site_s3_reuse_or_open_creating_branch() -> None:
    ctx = FakeContext()
    _keeper(ctx)
    with patch(
        "claude_bundles.container_skills_dump._navigate",
        new=AsyncMock(),
    ):
        page = await _reuse_or_open(ctx, "https://claude.ai/chat/missing")  # type: ignore[arg-type]
    await _stop_ctx(ctx)
    assert page.is_closed()


@pytest.mark.asyncio
async def test_site_s3_reuse_branch_skips_close_of_match() -> None:
    ctx = FakeContext()
    existing = _keeper(ctx, "https://claude.ai/chat/abc")
    page = await _reuse_or_open(ctx, "https://claude.ai/chat/abc")  # type: ignore[arg-type]
    assert page is existing
    await _stop_ctx(ctx)
    assert not existing.is_closed()


@pytest.mark.asyncio
async def test_site_s4_pick_chat_page_creates_and_stop_closes() -> None:
    ctx = FakeContext()
    _keeper(ctx, "https://example.com/not-claude")
    page = await pick_chat_page(ctx)  # type: ignore[arg-type]
    await _stop_ctx(ctx)
    assert page.is_closed()


@pytest.mark.asyncio
async def test_site_s4_reuse_scored_branch() -> None:
    ctx = FakeContext()
    existing = _keeper(ctx, "https://claude.ai/new")
    page = await pick_chat_page(ctx)  # type: ignore[arg-type]
    assert page is existing
    await _stop_ctx(ctx)
    assert not existing.is_closed()


@pytest.mark.asyncio
async def test_site_s5_pick_chat_page_creates_with_chat_url() -> None:
    ctx = FakeContext()
    want = "https://claude.ai/chat/target"
    page = await _pick_chat_page(ctx, chat_url=want)  # type: ignore[arg-type]
    _keeper(ctx)
    await _stop_ctx(ctx)
    assert page.is_closed()


@pytest.mark.asyncio
async def test_site_s5_reuse_matching_chat_url() -> None:
    ctx = FakeContext()
    existing = _keeper(ctx, "https://claude.ai/chat/target")
    page = await _pick_chat_page(ctx, chat_url="https://claude.ai/chat/target")  # type: ignore[arg-type]
    assert page is existing
    await _stop_ctx(ctx)
    assert not existing.is_closed()


@pytest.mark.asyncio
async def test_connect_cdp_returns_wrapped_stop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from claude_bundles import skills_ui_panel as mod

    ctx = FakeContext()
    existing = _keeper(ctx, "https://claude.ai/plugins/yours")

    browser = AsyncMock()
    browser.contexts = [ctx]

    pw = AsyncMock()
    pw.chromium.connect_over_cdp = AsyncMock(return_value=browser)

    apm = MagicMock()
    apm.start = AsyncMock(return_value=pw)
    monkeypatch.setattr(mod, "async_playwright", lambda: apm)
    with patch.object(mod, "_pick_best_page", new=AsyncMock(return_value=existing)):
        slot0, _b, out_ctx, page = await mod.connect_cdp("http://127.0.0.1:1")
    assert isinstance(slot0, PlaywrightStopWrapper)
    assert out_ctx is ctx
    assert page is existing
