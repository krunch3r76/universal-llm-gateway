"""Playwright stealth browser for CF-protected page fetching.

Supports headed mode (real display) for solving Cloudflare Turnstile
challenges that reject software-rendered headless environments. Also supports
interactive workflows via the ``actions`` parameter — click / fill / etc.
sequences that execute server-side in one atomic call, optionally wrapped in
``page.expect_download()`` when combined with ``save_to`` for click-triggered
PDF or binary captures.
"""

from __future__ import annotations

import logging
import os
import pathlib
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlparse

from .actions import apply_wait_for, execute_action
from .cloudflare import handle_cf_challenge, is_cf_challenge
from .owned_targets import (
    attached_close_enabled,
    begin_call_lifecycle,
    bind_session,
    clear_session_activity,
    close_owned_page,
    drop_session_binding,
    is_owned,
    lookup_session_target,
    register_target,
    session_idle_expired,
    session_key_lock,
    target_id_of,
    touch_session_activity,
    unregister_target,
    work_lock_for_owned_target,
)

logger = logging.getLogger(__name__)

# Re-exported for callers that only want the detector (e.g. app.py httpx fast path).
__all__ = [
    "BrowserResult",
    "download_with_browser",
    "fetch_with_browser",
    "is_cf_challenge",
]


@dataclass
class BrowserResult:
    url: str
    title: str
    content: str
    status: int
    cf_bypassed: bool
    is_html: bool
    screenshot: bytes | None = None
    screenshot_format: str = "jpeg"
    saved_screenshot_to: str | None = None
    # Populated only when save_to + actions captured a click-triggered download.
    download: dict[str, Any] | None = None
    # Populated on action failure: {error, failed_at, last_url}; also raises upstream
    # when the executor can't cleanly surface the error without aborting the fetch.
    action_failure: dict[str, Any] | None = field(default=None)


def _same_host(left: str, right: str) -> bool:
    """Return True when both URLs point at the same hostname."""
    return urlparse(left).hostname == urlparse(right).hostname


def _is_pdf_bytes(body: bytes) -> bool:
    """Return True when *body* begins with a PDF magic header."""
    return len(body) >= 4 and body[:4] == b"%PDF"


async def _resolve_attached_page(
    browser: Any,
    url: str,
    *,
    reuse_tab: bool = False,
    session_key: str | None = None,
) -> tuple[Any, str | None, bool, bool]:
    """Pick or create a CDP page; return ``(page, target_id, created, ttl_reap)``."""
    ctx = browser.contexts[0] if browser.contexts else await browser.new_context()
    ttl_reap_after_call = False

    if reuse_tab and session_key and attached_close_enabled():
        async with session_key_lock(session_key):
            if session_idle_expired(session_key):
                ttl_reap_after_call = True
                bound_id = lookup_session_target(session_key)
                if bound_id:
                    page_for_ttl = None
                    for page in ctx.pages:
                        tid = await target_id_of(page)
                        if tid == bound_id:
                            page_for_ttl = page
                            break
                    if page_for_ttl is not None:
                        await close_owned_page(page_for_ttl, bound_id)
                    elif is_owned(bound_id):
                        drop_session_binding(session_key)
                        unregister_target(bound_id)
                    else:
                        drop_session_binding(session_key)
                    clear_session_activity(session_key)

            bound_id = lookup_session_target(session_key)
            if bound_id:
                for page in ctx.pages:
                    tid = await target_id_of(page)
                    if tid == bound_id:
                        touch_session_activity(session_key)
                        return page, bound_id, False, False
                # Stale id — drop binding; do not re-bind orphan.
                drop_session_binding(session_key)
                clear_session_activity(session_key)

            page = await ctx.new_page()
            target_id = await target_id_of(page)
            if target_id:
                register_target(target_id)
                bind_session(session_key, target_id)
            return page, target_id, True, ttl_reap_after_call

    if not attached_close_enabled():
        existing_page = next(
            (pg for pg in ctx.pages if _same_host(pg.url, url)),
            None,
        )
        if existing_page is not None:
            tid = await target_id_of(existing_page)
            return existing_page, tid, False, False

    page = await ctx.new_page()
    target_id = await target_id_of(page)
    if target_id and attached_close_enabled():
        register_target(target_id)
    return page, target_id, True, False


async def download_with_browser(
    url: str,
    *,
    save_to: str,
    cdp_url: str,
    timeout_ms: int = 60_000,
) -> dict[str, object]:
    """Download a file via the authenticated CDP-attached Chrome session.

    Direct-URL path: navigates to *url* and captures a download event triggered
    by the target (Scribd-style signed-URL redirects, etc.). Used when the
    download URL is known in advance and no page interaction is needed.

    For click-triggered downloads (agent clicks a button and a PDF downloads),
    use ``fetch_with_browser(..., save_to=..., actions=[...])`` instead.

    Returns ``{"saved_to": path, "size": bytes, "url": final_url}``.
    """
    try:
        from playwright.async_api import async_playwright
    except ImportError as exc:
        raise RuntimeError(
            "playwright is not installed — run: pip install playwright && playwright install chromium"
        ) from exc

    save_path = pathlib.Path(save_to)
    save_path.parent.mkdir(parents=True, exist_ok=True)

    begin_call_lifecycle()
    async with async_playwright() as p:
        browser = await p.chromium.connect_over_cdp(cdp_url)
        target_id: str | None = None
        created = False
        ttl_reap = False
        try:
            ctx = (
                browser.contexts[0] if browser.contexts else await browser.new_context()
            )
            await ctx.grant_permissions([])
            page, target_id, created, ttl_reap = await _resolve_attached_page(
                browser, url, reuse_tab=False, session_key=None
            )

            async def _download_body() -> dict[str, object]:
                try:
                    # Inline PDFs render in Chrome's viewer and never fire a download event;
                    # capture navigation response bytes before waiting on expect_download.
                    resp = await page.goto(url, timeout=timeout_ms, wait_until="commit")
                    if resp is not None:
                        body = await resp.body()
                        if _is_pdf_bytes(body):
                            save_path.write_bytes(body)
                            size = len(body)
                            logger.info(
                                "Captured inline PDF %s → %s (%d bytes)",
                                url,
                                save_path,
                                size,
                            )
                            return {
                                "saved_to": str(save_path),
                                "size": size,
                                "url": resp.url,
                            }

                    async with page.expect_download(timeout=timeout_ms) as dl_info:
                        await page.reload(timeout=timeout_ms, wait_until="commit")

                    download = await dl_info.value
                    await download.save_as(str(save_path))
                    size = save_path.stat().st_size
                    logger.info("Downloaded %s → %s (%d bytes)", url, save_path, size)
                    return {
                        "saved_to": str(save_path),
                        "size": size,
                        "url": download.url,
                    }

                except Exception:
                    # Last resort: API fetch shares CDP context cookies, bypasses viewer shell.
                    logger.info(
                        "Download event failed for %s — trying context.request.get",
                        url,
                    )
                    api_resp = await ctx.request.get(url, timeout=timeout_ms)
                    if not api_resp.ok:
                        raise RuntimeError(
                            f"Download failed for {url}: HTTP {api_resp.status}"
                        )
                    body = await api_resp.body()
                    if not _is_pdf_bytes(body):
                        raise RuntimeError(
                            f"Download failed for {url}: response is not a PDF "
                            f"({len(body)} bytes)"
                        )
                    save_path.write_bytes(body)
                    size = len(body)
                    logger.info(
                        "API fetched PDF %s → %s (%d bytes)", url, save_path, size
                    )
                    return {"saved_to": str(save_path), "size": size, "url": url}

            work_lock = work_lock_for_owned_target(target_id)
            if work_lock is not None:
                async with work_lock:
                    return await _download_body()
            return await _download_body()
        finally:
            if created and attached_close_enabled():
                await close_owned_page(page, target_id)


async def fetch_with_browser(
    url: str,
    *,
    timeout_ms: int = 30_000,
    cf_wait_ms: int = 30_000,
    selector: str | None = None,
    headless: bool | None = None,
    cdp_url: str | None = None,
    screenshot: bool = False,
    screenshot_format: str = "jpeg",
    screenshot_quality: int = 80,
    wait_for: dict[str, Any] | None = None,
    actions: list[dict[str, Any]] | None = None,
    save_to: str | None = None,
    save_screenshot_to: str | None = None,
    reuse_tab: bool = False,
    session_key: str | None = None,
) -> BrowserResult:
    """Fetch *url* with Chromium + stealth patches, optionally driving an action sequence.

    When *cdp_url* is set, attach to an already-running Chrome/Chromium session
    via the DevTools Protocol. This is the most reliable path for CF-protected
    sites and the required path for authenticated workflows (user's live
    profile on the CDP host).

    After navigating and optional CF bypass, the flow is:
      1. Apply *wait_for* spec (selector/networkidle/timeout_ms), if any
      2. Execute *actions* sequentially (click/fill/press/select/hover/wait_*)
      3. If *save_to* is set together with actions, wrap the action sequence in
         ``page.expect_download()`` — whichever action triggers a browser
         download event, capture it and save to *save_to*
      4. Extract content (selector or full HTML) and optional screenshot
      5. If *save_screenshot_to* is set, persist the screenshot bytes to that
         path on the local (CDP host) filesystem

    Returns a :class:`BrowserResult` with ``download`` populated when save_to
    captured a file, and ``action_failure`` populated (plus raised exception
    chain in logs) when an action could not execute.
    """
    try:
        from playwright.async_api import async_playwright
    except ImportError as exc:
        raise RuntimeError(
            "playwright is not installed — run: pip install playwright && playwright install chromium"
        ) from exc

    stealth_cfg = None
    try:
        from playwright_stealth import Stealth

        stealth_cfg = Stealth()
    except ImportError:
        logger.info("playwright_stealth not available — running without stealth")

    if headless is None:
        headless = not bool(os.environ.get("DISPLAY"))

    begin_call_lifecycle()
    async with async_playwright() as p:
        attached_browser = bool(cdp_url)
        target_id: str | None = None
        created_this_call = False
        ttl_reap_after_call = False
        if cdp_url:
            logger.info("Attaching to live Chrome via CDP: %s", cdp_url)
            browser = await p.chromium.connect_over_cdp(cdp_url)
        else:
            browser = await p.chromium.launch(
                headless=headless,
                args=["--disable-blink-features=AutomationControlled"],
            )
        try:
            if attached_browser:
                page, target_id, created_this_call, ttl_reap_after_call = (
                    await _resolve_attached_page(
                        browser,
                        url,
                        reuse_tab=reuse_tab,
                        session_key=session_key,
                    )
                )
            else:
                ctx = await browser.new_context(
                    user_agent=(
                        "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
                        "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
                    ),
                    viewport={"width": 1920, "height": 1080},
                )
                page = await ctx.new_page()
                if stealth_cfg:
                    await stealth_cfg.apply_stealth_async(page)

            async def _fetch_body() -> BrowserResult:
                need_navigation = page.url != url
                if need_navigation:
                    resp = await page.goto(
                        url, timeout=timeout_ms, wait_until="domcontentloaded"
                    )
                else:
                    resp = None
                status = resp.status if resp else 0
                html = await page.content()

                cf_bypassed = await handle_cf_challenge(page, html, url, cf_wait_ms)
                if cf_bypassed:
                    html = await page.content()

                download_meta: dict[str, Any] | None = None
                action_failure: dict[str, Any] | None = None

                if wait_for:
                    try:
                        await apply_wait_for(page, wait_for)
                    except Exception as exc:
                        logger.warning("wait_for failed for %s: %s", url, exc)
                        action_failure = {
                            "error": f"wait_for failed: {exc}",
                            "failed_at": -1,
                            "last_url": page.url,
                        }

                if actions and not action_failure:
                    download_meta, action_failure = await _run_actions(
                        page, actions, save_to=save_to, timeout_ms=timeout_ms
                    )
                    html = await page.content()

                title = await page.title()
                final_url = page.url

                img_bytes, img_format = await maybe_screenshot(
                    page, screenshot, screenshot_format, screenshot_quality
                )

                saved_screenshot_to: str | None = None
                if img_bytes and save_screenshot_to:
                    saved_screenshot_to = save_screenshot_file(
                        img_bytes, save_screenshot_to
                    )

                if selector and cf_bypassed and not action_failure:
                    extracted = await _extract_by_selector(page, selector)
                    if extracted:
                        return BrowserResult(
                            url=final_url,
                            title=title,
                            content=extracted,
                            status=status,
                            cf_bypassed=cf_bypassed,
                            is_html=False,
                            screenshot=img_bytes,
                            screenshot_format=img_format,
                            saved_screenshot_to=saved_screenshot_to,
                            download=download_meta,
                            action_failure=action_failure,
                        )

                return BrowserResult(
                    url=final_url,
                    title=title,
                    content=html,
                    status=status,
                    cf_bypassed=cf_bypassed,
                    is_html=True,
                    screenshot=img_bytes,
                    screenshot_format=img_format,
                    saved_screenshot_to=saved_screenshot_to,
                    download=download_meta,
                    action_failure=action_failure,
                )

            owned_lock = work_lock_for_owned_target(target_id)
            if owned_lock is not None:
                async with owned_lock:
                    return await _fetch_body()
            return await _fetch_body()
        finally:
            retain_session = bool(reuse_tab and session_key)
            if (
                ttl_reap_after_call
                and attached_browser
                and attached_close_enabled()
                and session_key
            ):
                async with session_key_lock(session_key):
                    await close_owned_page(page, target_id)
                    drop_session_binding(session_key)
                    clear_session_activity(session_key)
            elif retain_session and session_key and attached_close_enabled():
                touch_session_activity(session_key)
            if (
                attached_browser
                and created_this_call
                and attached_close_enabled()
                and not retain_session
                and not ttl_reap_after_call
            ):
                await close_owned_page(page, target_id)
            if not attached_browser:
                await browser.close()


async def _run_actions(
    page: Any,
    actions: list[dict[str, Any]],
    *,
    save_to: str | None,
    timeout_ms: int,
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    """Execute *actions* sequentially; optionally capture a click-triggered download.

    Returns ``(download_meta, action_failure)``. At most one is non-None when the
    sequence completes normally; if a download is expected but the sequence
    fails before the download event, ``action_failure`` is populated and
    ``download_meta`` is None.
    """
    if save_to:
        save_path = pathlib.Path(save_to)
        save_path.parent.mkdir(parents=True, exist_ok=True)
        try:
            async with page.expect_download(timeout=timeout_ms) as dl_info:
                await _execute_action_sequence(page, actions)
            download = await dl_info.value
            await download.save_as(str(save_path))
            size = save_path.stat().st_size
            logger.info("Click-triggered download → %s (%d bytes)", save_path, size)
            return (
                {"saved_to": str(save_path), "size": size, "url": download.url},
                None,
            )
        except Exception as exc:
            logger.warning("Download capture failed during actions: %s", exc)
            return None, _action_failure_payload(exc, page)

    try:
        await _execute_action_sequence(page, actions)
        return None, None
    except Exception as exc:
        logger.warning("Action sequence failed: %s", exc)
        return None, _action_failure_payload(exc, page)


async def _execute_action_sequence(page: Any, actions: list[dict[str, Any]]) -> None:
    """Run actions in order. Tags the raised exception with ``_failed_at`` index."""
    for idx, action in enumerate(actions):
        try:
            await execute_action(page, action)
        except Exception as exc:
            exc._failed_at = idx
            raise


def _action_failure_payload(exc: Exception, page: Any) -> dict[str, Any]:
    """Build the structured action failure dict returned alongside BrowserResult."""
    failed_at = getattr(exc, "_failed_at", -1)
    last_url = ""
    try:
        last_url = page.url
    except Exception:
        pass
    return {
        "error": str(exc),
        "failed_at": failed_at,
        "last_url": last_url,
    }


async def _capture_root_scroll_state(page: Any) -> dict[str, Any] | None:
    """Snapshot root scroll position and inline overflow styles before screenshot."""
    try:
        return await page.evaluate("""() => {
            const html = document.documentElement;
            const body = document.body;
            const styleState = (el) => ({
                overflow: el?.style?.overflow ?? "",
                overflowX: el?.style?.overflowX ?? "",
                overflowY: el?.style?.overflowY ?? "",
            });
            return {
                scrollX: window.scrollX,
                scrollY: window.scrollY,
                html: styleState(html),
                body: styleState(body),
            };
        }""")
    except Exception as exc:
        logger.debug("Unable to snapshot scroll state before screenshot: %s", exc)
        return None


async def _restore_root_scroll_state(page: Any, state: dict[str, Any] | None) -> None:
    """Restore root scrolling after Playwright full-page screenshot side effects."""
    if state is None:
        return
    try:
        await page.evaluate(
            """(state) => {
                const html = document.documentElement;
                const body = document.body;
                const restore = (el, styles) => {
                    if (!el || !styles) return;
                    el.style.overflow = styles.overflow ?? "";
                    el.style.overflowX = styles.overflowX ?? "";
                    el.style.overflowY = styles.overflowY ?? "";
                };
                restore(html, state.html);
                restore(body, state.body);
                window.scrollTo(state.scrollX ?? 0, state.scrollY ?? 0);
            }""",
            state,
        )
    except Exception as exc:
        logger.warning("Failed to restore scroll state after screenshot: %s", exc)


async def maybe_screenshot(
    page: Any, screenshot: bool, screenshot_format: str, screenshot_quality: int
) -> tuple[bytes | None, str]:
    """Capture a full-page screenshot when requested, returning (bytes, format)."""
    img_format = screenshot_format if screenshot_format in ("png", "jpeg") else "jpeg"
    if not screenshot:
        return None, img_format
    kwargs: dict[str, object] = {"full_page": True, "type": img_format}
    if img_format == "jpeg":
        kwargs["quality"] = max(1, min(100, screenshot_quality))
    scroll_state = await _capture_root_scroll_state(page)
    try:
        return await page.screenshot(**kwargs), img_format
    except Exception as exc:
        logger.warning("Screenshot failed: %s", exc)
        return None, img_format
    finally:
        await _restore_root_scroll_state(page, scroll_state)


def save_screenshot_file(img_bytes: bytes, save_screenshot_to: str) -> str:
    """Persist screenshot bytes to the given host path; return the absolute path."""
    path = pathlib.Path(save_screenshot_to)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(img_bytes)
    logger.info("Saved screenshot → %s (%d bytes)", path, len(img_bytes))
    return str(path)


async def _extract_by_selector(page: Any, selector: str) -> str:
    """Concatenate inner_text of all matching elements; empty string if none."""
    elements = await page.query_selector_all(selector)
    parts = [t for el in elements if (t := (await el.inner_text()).strip())]
    return "\n\n".join(parts) if parts else ""
