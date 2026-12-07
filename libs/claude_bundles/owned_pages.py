"""Register and close Playwright pages created through module ``new_page()`` calls."""

from __future__ import annotations

import logging
import weakref
from typing import Any

logger = logging.getLogger(__name__)

_REGISTRY: weakref.WeakKeyDictionary[Any, OwnedPages] = weakref.WeakKeyDictionary()


class OwnedPages:
    """Per-context list of pages this helper created."""

    def __init__(self) -> None:
        self._pages: list[Any] = []

    async def new_page(self, context: Any) -> Any:
        page = await context.new_page()
        self._pages.append(page)
        return page

    async def close_all(self, context: Any) -> None:
        if not self._pages:
            return
        try:
            context_pages = list(context.pages)
        except Exception:
            logger.exception("close_owned_pages: failed reading context.pages")
            context_pages = []

        non_owned = [p for p in context_pages if p not in self._pages]
        to_close = list(self._pages)
        if not non_owned and to_close:
            keep = next((p for p in to_close if p in context_pages), to_close[0])
            logger.info(
                "close_owned_pages: leaving earliest open owned page open (last-page guard)"
            )
            to_close = [p for p in to_close if p is not keep]

        for page in reversed(to_close):
            if page not in self._pages:
                continue
            try:
                if page.is_closed():
                    self._pages.remove(page)
                    continue
            except Exception:
                logger.exception("close_owned_pages: is_closed() failed")
            try:
                await page.close()
            except Exception:
                logger.exception("close_owned_pages: page.close() failed")
            if page in self._pages:
                self._pages.remove(page)


def owned_pages_for(context: Any) -> OwnedPages:
    reg = _REGISTRY.get(context)
    if reg is None:
        reg = OwnedPages()
        _REGISTRY[context] = reg
    return reg


async def new_owned_page(context: Any) -> Any:
    """Create a page through Playwright and register it for later close."""
    return await owned_pages_for(context).new_page(context)


async def close_owned_pages(context: Any) -> None:
    """Close registered pages for *context*; never raises."""
    reg = _REGISTRY.get(context)
    if reg is None:
        return
    await reg.close_all(context)
    if not reg._pages:
        _REGISTRY.pop(context, None)


class PlaywrightStopWrapper:
    """Thin delegate whose ``stop`` closes owned pages before Playwright stops."""

    def __init__(self, pw: Any, context: Any) -> None:
        object.__setattr__(self, "_pw", pw)
        object.__setattr__(self, "_context", context)
        object.__setattr__(self, "_stopped", False)

    def __getattr__(self, name: str) -> Any:
        return getattr(object.__getattribute__(self, "_pw"), name)

    async def stop(self) -> None:
        if object.__getattribute__(self, "_stopped"):
            return
        try:
            await close_owned_pages(object.__getattribute__(self, "_context"))
        finally:
            try:
                await object.__getattribute__(self, "_pw").stop()
            finally:
                object.__setattr__(self, "_stopped", True)
