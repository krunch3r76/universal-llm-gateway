"""Bounded polling helpers for claude.ai chat and /code model picker CDP steps."""

from __future__ import annotations

import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

PICKER_STEP_DEADLINE_MS = 4000
PICKER_POLL_INTERVAL_MS = 150
PICKER_MENU_OPEN_MAX_CLICKS = 6

_DOM_CENSUS_JS = """() => ({
  menu_count: document.querySelectorAll('[role="menu"]').length,
  menuitemradio_count: document.querySelectorAll('[role="menuitemradio"]').length,
  visibility_state: document.visibilityState,
  has_focus: document.hasFocus(),
  page_url: location.href,
})"""

ReadyFn = Callable[[], Awaitable[bool]]
ActFn = Callable[[int], Awaitable[None]]


@dataclass(frozen=True)
class PollResult:
    ok: bool
    elapsed_ms: int
    attempts: int
    act_clicks: int


def _elapsed_ms(start: float) -> int:
    return int((time.monotonic() - start) * 1000)


async def poll_step(
    page,
    *,
    ready: ReadyFn,
    act: ActFn | None = None,
    deadline_ms: int = PICKER_STEP_DEADLINE_MS,
    interval_ms: int = PICKER_POLL_INTERVAL_MS,
    max_acts: int = PICKER_MENU_OPEN_MAX_CLICKS,
) -> PollResult:
    """Poll ``ready()`` until true or ``deadline_ms``; optional bounded ``act(click_n)``."""
    start = time.monotonic()
    attempts = 0
    act_clicks = 0
    while True:
        attempts += 1
        if await ready():
            return PollResult(True, _elapsed_ms(start), attempts, act_clicks)
        if _elapsed_ms(start) >= deadline_ms:
            return PollResult(False, _elapsed_ms(start), attempts, act_clicks)
        if act is not None and act_clicks < max_acts:
            await act(act_clicks)
            act_clicks += 1
        await page.wait_for_timeout(interval_ms)


async def gather_dom_evidence(page) -> dict[str, object]:
    raw = await page.evaluate(_DOM_CENSUS_JS)
    if not isinstance(raw, dict):
        return {
            "menu_count": 0,
            "menuitemradio_count": 0,
            "visibility_state": "",
            "has_focus": False,
            "page_url": "",
        }
    return {
        "menu_count": int(raw.get("menu_count") or 0),
        "menuitemradio_count": int(raw.get("menuitemradio_count") or 0),
        "visibility_state": str(raw.get("visibility_state") or ""),
        "has_focus": bool(raw.get("has_focus")),
        "page_url": str(raw.get("page_url") or ""),
    }


async def _locator_visible_count(locator) -> tuple[int, bool]:
    count = int(await locator.count())
    if count <= 0:
        return 0, False
    try:
        visible = bool(await locator.first.is_visible())
    except Exception:
        visible = False
    return count, visible


async def chat_dropdown_trigger_evidence(page) -> dict[str, object]:
    btn = page.locator('[data-testid="model-selector-dropdown"]')
    count, visible = await _locator_visible_count(btn)
    return {"trigger_count": count, "trigger_visible": visible}


async def locator_trigger_evidence(page, selector: str) -> dict[str, object]:
    btn = page.locator(selector)
    count, visible = await _locator_visible_count(btn)
    return {"trigger_count": count, "trigger_visible": visible}


async def build_step_failure_evidence(
    page,
    *,
    chip_label: str = "",
    trigger_evidence: dict[str, object] | None = None,
) -> dict[str, object]:
    out = await gather_dom_evidence(page)
    out["chip_label"] = chip_label
    if trigger_evidence:
        out.update(trigger_evidence)
    return out


def merge_poll_failure(
    result: dict,
    poll: PollResult,
    evidence: dict[str, object],
) -> dict:
    """Attach poll stats and DOM evidence; preserve existing keys and step name."""
    merged = dict(result)
    merged["elapsed_ms"] = poll.elapsed_ms
    merged["attempts"] = poll.attempts
    for key, value in evidence.items():
        merged[key] = value
    return merged
