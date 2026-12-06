"""Bounded polling helpers for claude.ai chat and /code model picker CDP steps."""

from __future__ import annotations

import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

PICKER_STEP_DEADLINE_MS = 4000
PICKER_POLL_INTERVAL_MS = 150
PICKER_TOGGLE_MAX_CLICKS = 3
PICKER_TOGGLE_RECLICK_MIN_MS = 1200
PICKER_CLICK_TIMEOUT_MS = 1000
# Legacy alias — toggle opens use ``PICKER_TOGGLE_MAX_CLICKS`` only.
PICKER_MENU_OPEN_MAX_CLICKS = PICKER_TOGGLE_MAX_CLICKS

_DOM_CENSUS_JS = """() => ({
  menu_count: document.querySelectorAll('[role="menu"]').length,
  menuitemradio_count: document.querySelectorAll('[role="menuitemradio"]').length,
  visibility_state: document.visibilityState,
  has_focus: document.hasFocus(),
  page_url: location.href,
})"""

ReadyFn = Callable[[], Awaitable[bool]]
ActFn = Callable[[int], Awaitable[None]]
ClickFn = Callable[[], Awaitable[None]]
OpenFn = Callable[[], Awaitable[bool]]


@dataclass(frozen=True)
class PollResult:
    ok: bool
    elapsed_ms: int
    attempts: int
    act_clicks: int
    last_error: str | None = None


def _elapsed_ms(start: float) -> int:
    return int((time.monotonic() - start) * 1000)


async def safe_locator_click(
    locator, *, timeout: int = PICKER_CLICK_TIMEOUT_MS
) -> None:
    """Click only when the locator exists; bounded Playwright timeout."""
    if not int(await locator.count()):
        raise RuntimeError("picker_click_locator_missing")
    await locator.first.click(force=True, timeout=timeout)


async def trigger_reports_open(locator) -> bool:
    """True when the toggle trigger attests open (aria-expanded / data-state)."""
    if not int(await locator.count()):
        return False
    first = locator.first
    expanded = await first.get_attribute("aria-expanded")
    if (expanded or "").strip().lower() == "true":
        return True
    state = await first.get_attribute("data-state")
    return (state or "").strip().lower() == "open"


async def poll_step(
    page,
    *,
    ready: ReadyFn,
    act: ActFn | None = None,
    deadline_ms: int = PICKER_STEP_DEADLINE_MS,
    interval_ms: int = PICKER_POLL_INTERVAL_MS,
    max_acts: int = PICKER_TOGGLE_MAX_CLICKS,
) -> PollResult:
    """Poll ``ready()`` until true or ``deadline_ms``; optional bounded ``act(click_n)``."""
    start = time.monotonic()
    attempts = 0
    act_clicks = 0
    last_error: str | None = None
    while True:
        attempts += 1
        try:
            ready_ok = await ready()
        except Exception as exc:
            last_error = str(exc)
            ready_ok = False
        if ready_ok:
            return PollResult(
                True, _elapsed_ms(start), attempts, act_clicks, last_error
            )
        if _elapsed_ms(start) >= deadline_ms:
            return PollResult(
                False, _elapsed_ms(start), attempts, act_clicks, last_error
            )
        if act is not None and act_clicks < max_acts:
            try:
                await act(act_clicks)
                act_clicks += 1
            except Exception as exc:
                last_error = str(exc)
        await page.wait_for_timeout(interval_ms)


async def open_toggle_step(
    page,
    *,
    is_ready: ReadyFn,
    click: ClickFn,
    is_open: OpenFn | None = None,
    is_closed: OpenFn | None = None,
    recovery_before_reclick: ClickFn | None = None,
    deadline_ms: int = PICKER_STEP_DEADLINE_MS,
    interval_ms: int = PICKER_POLL_INTERVAL_MS,
) -> PollResult:
    """Open a toggle menu: at most one click until 1200ms + closed, then re-click (max 3)."""
    start = time.monotonic()
    attempts = 0
    act_clicks = 0
    last_error: str | None = None
    last_click_at: float | None = None

    async def _ready() -> bool:
        nonlocal last_error
        try:
            return await is_ready()
        except Exception as exc:
            last_error = str(exc)
            return False

    async def _open() -> bool:
        nonlocal last_error
        if is_open is None:
            return False
        try:
            return await is_open()
        except Exception as exc:
            last_error = str(exc)
            return False

    async def _closed() -> bool:
        nonlocal last_error
        if is_closed is not None:
            try:
                return await is_closed()
            except Exception as exc:
                last_error = str(exc)
                return True
        return not await _open()

    async def _click_once() -> None:
        nonlocal act_clicks, last_click_at, last_error
        if act_clicks >= PICKER_TOGGLE_MAX_CLICKS:
            return
        try:
            await click()
            act_clicks += 1
            last_click_at = time.monotonic()
        except Exception as exc:
            last_error = str(exc)

    while True:
        attempts += 1
        if await _ready():
            return PollResult(
                True, _elapsed_ms(start), attempts, act_clicks, last_error
            )
        if _elapsed_ms(start) >= deadline_ms:
            return PollResult(
                False, _elapsed_ms(start), attempts, act_clicks, last_error
            )

        already_open = await _open()
        if await _ready():
            return PollResult(
                True, _elapsed_ms(start), attempts, act_clicks, last_error
            )

        if act_clicks == 0:
            if not already_open:
                await _click_once()
        else:
            since_ms = (
                int((time.monotonic() - last_click_at) * 1000)
                if last_click_at is not None
                else PICKER_TOGGLE_RECLICK_MIN_MS
            )
            if (
                act_clicks < PICKER_TOGGLE_MAX_CLICKS
                and since_ms >= PICKER_TOGGLE_RECLICK_MIN_MS
                and await _closed()
            ):
                if recovery_before_reclick is not None:
                    try:
                        await recovery_before_reclick()
                    except Exception as exc:
                        last_error = str(exc)
                await _click_once()

        await page.wait_for_timeout(interval_ms)


async def safe_field(name: str, coro: Awaitable[Any]) -> tuple[Any, list[str]]:
    try:
        return await coro, []
    except Exception as exc:
        return None, [f"{name}: {exc}"]


async def gather_dom_evidence(page) -> dict[str, object]:
    raw, errs = await safe_field("dom_census", page.evaluate(_DOM_CENSUS_JS))
    errors: list[str] = list(errs)
    if not isinstance(raw, dict):
        if not errors:
            errors.append("dom_census: invalid_payload")
        return {
            "menu_count": None,
            "menuitemradio_count": None,
            "visibility_state": None,
            "has_focus": None,
            "page_url": None,
            "evidence_errors": errors,
        }
    return {
        "menu_count": int(raw.get("menu_count") or 0),
        "menuitemradio_count": int(raw.get("menuitemradio_count") or 0),
        "visibility_state": str(raw.get("visibility_state") or ""),
        "has_focus": bool(raw.get("has_focus")),
        "page_url": str(raw.get("page_url") or ""),
        **({"evidence_errors": errors} if errors else {}),
    }


async def _locator_visible_count(locator) -> tuple[int | None, bool | None, list[str]]:
    errors: list[str] = []
    try:
        count = int(await locator.count())
    except Exception as exc:
        return None, None, [f"trigger_count: {exc}"]
    if count <= 0:
        return 0, False, errors
    try:
        visible = bool(await locator.first.is_visible())
    except Exception as exc:
        errors.append(f"trigger_visible: {exc}")
        visible = None
    return count, visible, errors


async def chat_dropdown_trigger_evidence(page) -> dict[str, object]:
    btn = page.locator('[data-testid="model-selector-dropdown"]')
    count, visible, errors = await _locator_visible_count(btn)
    out: dict[str, object] = {"trigger_count": count, "trigger_visible": visible}
    if errors:
        out["evidence_errors"] = errors
    return out


async def locator_trigger_evidence(page, selector: str) -> dict[str, object]:
    btn = page.locator(selector)
    count, visible, errors = await _locator_visible_count(btn)
    out: dict[str, object] = {"trigger_count": count, "trigger_visible": visible}
    if errors:
        out["evidence_errors"] = errors
    return out


def _merge_evidence_errors(target: dict[str, object], extra: list[str]) -> None:
    if not extra:
        return
    existing = target.get("evidence_errors")
    if isinstance(existing, list):
        target["evidence_errors"] = [*existing, *extra]
    else:
        target["evidence_errors"] = list(extra)


async def build_step_failure_evidence(
    page,
    *,
    chip_label: str | None = "",
    chip_label_error: list[str] | None = None,
    trigger_evidence: dict[str, object] | None = None,
) -> dict[str, object]:
    out = await gather_dom_evidence(page)
    if chip_label_error:
        _merge_evidence_errors(out, chip_label_error)
        out["chip_label"] = None
    else:
        out["chip_label"] = chip_label
    if trigger_evidence:
        trig = dict(trigger_evidence)
        trig_errors = trig.pop("evidence_errors", None)
        out.update(trig)
        if isinstance(trig_errors, list):
            _merge_evidence_errors(out, trig_errors)
    return out


async def collect_chat_picker_failure_evidence(page) -> dict[str, object]:
    from claude_bundles.chat_model_select import current_model_label

    chip, chip_err = await safe_field("chip_label", current_model_label(page))
    trigger = await chat_dropdown_trigger_evidence(page)
    return await build_step_failure_evidence(
        page,
        chip_label=chip if isinstance(chip, str) else "",
        chip_label_error=chip_err,
        trigger_evidence=trigger,
    )


def merge_poll_failure(
    result: dict,
    poll: PollResult | None,
    evidence: dict[str, object],
) -> dict:
    """Attach poll stats and DOM evidence; preserve existing keys and step name."""
    step = result.get("step")
    merged = dict(result)
    if poll is not None:
        merged["elapsed_ms"] = poll.elapsed_ms
        merged["attempts"] = poll.attempts
        merged["act_clicks"] = poll.act_clicks
        if poll.last_error:
            merged["poll_last_error"] = poll.last_error
    for key, value in evidence.items():
        merged[key] = value
    if step is not None:
        merged["step"] = step
    return merged
