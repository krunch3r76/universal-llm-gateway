"""Bounded polling helpers for claude.ai chat and /code model picker CDP steps.

Every picker step is one act followed by a poll for an observable end state
under a deadline. Three rules hold for every helper here:

- A read is bounded (``bounded``). A detached node costs one
  ``PICKER_READ_TIMEOUT_MS``, never Playwright's 30 s default, so a step ends
  within its deadline plus one read (or one click) timeout.
- A read that raises or times out is *unknown*. Unknown never sends Escape and
  never clicks a toggle a second time.
- A toggle is clicked again only when it is confirmed closed: the trigger
  attests closed and no menu content is attached, ready or still mounting.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

PICKER_STEP_DEADLINE_MS = 4000
PICKER_POLL_INTERVAL_MS = 150
PICKER_TOGGLE_MAX_CLICKS = 3
PICKER_TOGGLE_RECLICK_MIN_MS = 1200
PICKER_CLICK_TIMEOUT_MS = 1000
PICKER_READ_TIMEOUT_MS = 750
PICKER_CLOSE_DEADLINE_MS = 1500
PICKER_CLOSE_MAX_ESCAPES = 3
PICKER_HOVER_REVEAL_MS = 600
# Outer guard on one click or key press: the native timeout fires first.
_ACT_GUARD_MS = PICKER_CLICK_TIMEOUT_MS + 100
# Legacy alias — toggle opens use ``PICKER_TOGGLE_MAX_CLICKS`` only.
PICKER_MENU_OPEN_MAX_CLICKS = PICKER_TOGGLE_MAX_CLICKS

_DOM_CENSUS_JS = """() => ({
  menu_count: document.querySelectorAll('[role="menu"]').length,
  menuitemradio_count: document.querySelectorAll('[role="menuitemradio"]').length,
  visibility_state: document.visibilityState,
  has_focus: document.hasFocus(),
  page_url: location.href,
})"""

# Menu shells and rows, ready or still mounting. Live claude.ai (2026-12-06)
# keeps none of these attached while every picker is closed.
_MENU_CONTENT_JS = """() => document.querySelectorAll(
  '[role="menu"], [role="menuitem"], [role="menuitemradio"]').length"""

ReadyFn = Callable[[], Awaitable[bool]]
ActFn = Callable[[int], Awaitable[None]]
ClickFn = Callable[[], Awaitable[None]]
StateFn = Callable[[], Awaitable[bool | None]]
LabelFn = Callable[[], Awaitable[str]]


class PickerReadTimeoutError(RuntimeError):
    """A bounded picker read or act did not answer in time."""


class PickerClickNotDispatchedError(RuntimeError):
    """The click target was absent, so no click was sent."""


@dataclass(frozen=True)
class PollResult:
    ok: bool
    elapsed_ms: int
    attempts: int
    act_clicks: int
    last_error: str | None = None


@dataclass(frozen=True)
class LabelPoll:
    """Outcome of ``poll_label``: ``label`` is the last non-empty label read."""

    ok: bool
    label: str
    poll: PollResult


def _elapsed_ms(start: float) -> int:
    return int((time.monotonic() - start) * 1000)


def _error_text(exc: BaseException) -> str:
    return str(exc) or type(exc).__name__


async def bounded(
    awaitable: Awaitable[Any],
    *,
    timeout_ms: int = PICKER_READ_TIMEOUT_MS,
    what: str = "read",
) -> Any:
    """Await one picker read or act, at most ``timeout_ms``.

    Raises ``PickerReadTimeoutError`` on overrun. The cancelled Playwright call is
    dropped by its connection; nothing is left to await.
    """
    try:
        return await asyncio.wait_for(awaitable, timeout=max(timeout_ms, 1) / 1000)
    except TimeoutError as exc:
        raise PickerReadTimeoutError(f"picker_timeout:{what}:{timeout_ms}ms") from exc


async def locator_count(locator, *, what: str = "count") -> int:
    """Bounded ``locator.count()``."""
    return int(await bounded(locator.count(), what=what))


async def safe_locator_click(
    locator, *, timeout: int = PICKER_CLICK_TIMEOUT_MS
) -> None:
    """Click the first match under a native timeout and an outer guard.

    Raises ``PickerClickNotDispatchedError`` when nothing matches.
    """
    if not await locator_count(locator, what="click_target_count"):
        raise PickerClickNotDispatchedError("picker_click_locator_missing")
    await bounded(
        locator.first.click(force=True, timeout=timeout),
        timeout_ms=timeout + 100,
        what="click",
    )


async def trigger_open_state(locator) -> bool | None:
    """What the toggle trigger attests: True open, False closed, None silent.

    ``None`` covers an absent node and a node that carries neither
    ``aria-expanded`` nor ``data-state``. Read errors and timeouts raise;
    callers treat them as unknown.
    """
    if not await locator_count(locator, what="trigger_count"):
        return None
    first = locator.first
    expanded = await bounded(first.get_attribute("aria-expanded"), what="aria-expanded")
    state = await bounded(first.get_attribute("data-state"), what="data-state")
    expanded_text = str(expanded or "").strip().lower()
    state_text = str(state or "").strip().lower()
    if expanded_text == "true" or state_text == "open":
        return True
    if expanded_text == "false" or state_text == "closed":
        return False
    return None


async def menu_content_count(page) -> int:
    """Count attached menu shells and rows (bounded; raises when unreadable)."""
    raw = await bounded(page.evaluate(_MENU_CONTENT_JS), what="menu_content")
    if isinstance(raw, bool) or not isinstance(raw, int):
        raise RuntimeError("picker_menu_content_invalid")
    return raw


async def menu_content_grew(page) -> ReadyFn:
    """Probe for a submenu: True once menu content exceeds the count now.

    Call before the act that opens the submenu; the parent menu is already
    attached. An unreadable baseline makes every later probe raise (unknown).
    """
    try:
        base: int | None = await menu_content_count(page)
    except Exception:
        base = None

    async def _grew() -> bool:
        if base is None:
            raise RuntimeError("picker_menu_baseline_unknown")
        return await menu_content_count(page) > base

    return _grew


async def _probe(
    fn: Callable[[], Awaitable[Any]],
    *,
    start: float,
    deadline_ms: int,
    what: str,
) -> tuple[Any, str | None]:
    """Run one poll callback: ``(value, None)`` or ``(None, error)``.

    The callback may use the rest of the deadline plus one read timeout.
    Single reads inside it are bounded on their own.
    """
    budget = max(deadline_ms - _elapsed_ms(start), 0) + PICKER_READ_TIMEOUT_MS
    try:
        return await bounded(fn(), timeout_ms=budget, what=what), None
    except Exception as exc:
        return None, _error_text(exc)


async def poll_step(
    page,
    *,
    ready: ReadyFn,
    act: ActFn | None = None,
    deadline_ms: int = PICKER_STEP_DEADLINE_MS,
    interval_ms: int = PICKER_POLL_INTERVAL_MS,
    max_acts: int = PICKER_TOGGLE_MAX_CLICKS,
) -> PollResult:
    """Poll ``ready()`` until true or ``deadline_ms``; optional bounded ``act(n)``.

    Ends within ``deadline_ms`` plus one read timeout (or one act guard).
    """
    start = time.monotonic()
    attempts = 0
    act_clicks = 0
    last_error: str | None = None

    def _result(ok: bool) -> PollResult:
        return PollResult(ok, _elapsed_ms(start), attempts, act_clicks, last_error)

    while True:
        attempts += 1
        value, error = await _probe(
            ready, start=start, deadline_ms=deadline_ms, what="ready"
        )
        if error is not None:
            last_error = error
        if value:
            return _result(True)
        if _elapsed_ms(start) >= deadline_ms:
            return _result(False)
        if act is not None and act_clicks < max_acts:
            try:
                await bounded(act(act_clicks), timeout_ms=_ACT_GUARD_MS, what="act")
                act_clicks += 1
            except Exception as exc:
                last_error = _error_text(exc)
            if _elapsed_ms(start) >= deadline_ms:
                return _result(False)
        await page.wait_for_timeout(
            min(interval_ms, max(deadline_ms - _elapsed_ms(start), 0))
        )


async def open_toggle_step(
    page,
    *,
    is_ready: ReadyFn,
    click: ClickFn,
    trigger_state: StateFn,
    content_present: ReadyFn,
    recovery_before_reclick: ClickFn | None = None,
    deadline_ms: int = PICKER_STEP_DEADLINE_MS,
    interval_ms: int = PICKER_POLL_INTERVAL_MS,
) -> PollResult:
    """Open a toggle menu and poll until ``is_ready``.

    ``trigger_state`` is what the trigger attests (True open, False closed,
    None silent). ``content_present`` is True while any content of this menu
    is attached, ready or still mounting.

    First click: nothing reports open and at least one of the two reports
    closed. Later clicks: ``PICKER_TOGGLE_RECLICK_MIN_MS`` since the last
    attempt, both report closed, at most ``PICKER_TOGGLE_MAX_CLICKS`` landed;
    ``recovery_before_reclick`` (Escape) runs only there. A callback that
    raises or overruns is unknown and produces neither a click nor the
    recovery. Ends within ``deadline_ms`` plus one read or click timeout.
    """
    start = time.monotonic()
    attempts = 0
    act_clicks = 0
    last_error: str | None = None
    last_attempt_at: float | None = None

    def _result(ok: bool) -> PollResult:
        return PollResult(ok, _elapsed_ms(start), attempts, act_clicks, last_error)

    def _expired() -> bool:
        return _elapsed_ms(start) >= deadline_ms

    async def _read(fn: Callable[[], Awaitable[Any]], what: str) -> Any:
        nonlocal last_error
        value, error = await _probe(fn, start=start, deadline_ms=deadline_ms, what=what)
        if error is not None:
            last_error = error
        return value

    async def _attempt_click(*, recover: bool) -> None:
        nonlocal act_clicks, last_attempt_at, last_error
        if recover and recovery_before_reclick is not None:
            try:
                await bounded(
                    recovery_before_reclick(),
                    timeout_ms=_ACT_GUARD_MS,
                    what="recovery",
                )
            except Exception as exc:
                last_error = _error_text(exc)
        try:
            await bounded(click(), timeout_ms=_ACT_GUARD_MS, what="click")
            act_clicks += 1
        except PickerClickNotDispatchedError as exc:
            last_error = _error_text(exc)
            return
        except Exception as exc:
            # The click may have landed: space the next attempt as if it did.
            last_error = _error_text(exc)
        last_attempt_at = time.monotonic()

    while True:
        attempts += 1
        if await _read(is_ready, "ready") is True:
            return _result(True)
        if _expired():
            return _result(False)
        content = await _read(content_present, "content")
        if _expired():
            return _result(False)
        trigger_open = (
            None if content is True else await _read(trigger_state, "trigger")
        )
        if _expired():
            return _result(False)
        if content is not True and trigger_open is not True:
            if last_attempt_at is None:
                if content is False or trigger_open is False:
                    await _attempt_click(recover=False)
            elif (
                content is False
                and trigger_open is False
                and act_clicks < PICKER_TOGGLE_MAX_CLICKS
                and (time.monotonic() - last_attempt_at) * 1000
                >= PICKER_TOGGLE_RECLICK_MIN_MS
            ):
                await _attempt_click(recover=True)
            if _expired():
                return _result(False)
        await page.wait_for_timeout(
            min(interval_ms, max(deadline_ms - _elapsed_ms(start), 0))
        )


async def close_menus_step(
    page,
    *,
    deadline_ms: int = PICKER_CLOSE_DEADLINE_MS,
    interval_ms: int = PICKER_POLL_INTERVAL_MS,
) -> PollResult:
    """Press Escape, then poll until no menu content is attached.

    One Escape closes one menu level (live: an open More models or Effort
    submenu survives the first). Content still attached a full interval after
    an Escape gets the next one, at most ``PICKER_CLOSE_MAX_ESCAPES``.
    ``act_clicks`` is the number of Escapes sent. Returns at once when nothing
    was open. A page whose content cannot be read gives nothing to wait on,
    so the step returns ``ok=False`` without waiting; the next step's own
    poll decides.
    """
    start = time.monotonic()
    attempts = 0
    escapes = 0
    last_error: str | None = None

    def _result(ok: bool) -> PollResult:
        return PollResult(ok, _elapsed_ms(start), attempts, escapes, last_error)

    async def _escape() -> None:
        nonlocal escapes, last_error
        escapes += 1
        try:
            await bounded(
                page.keyboard.press("Escape"),
                timeout_ms=_ACT_GUARD_MS,
                what="escape",
            )
        except Exception as exc:
            last_error = _error_text(exc)

    await _escape()
    while True:
        attempts += 1
        try:
            if await menu_content_count(page) == 0:
                return _result(True)
        except Exception as exc:
            last_error = _error_text(exc)
            return _result(False)
        if _elapsed_ms(start) >= deadline_ms:
            if not last_error:
                last_error = "menu_close_deadline"
            return _result(False)
        if attempts > 1 and escapes < PICKER_CLOSE_MAX_ESCAPES:
            await _escape()
        await page.wait_for_timeout(
            min(interval_ms, max(deadline_ms - _elapsed_ms(start), 0))
        )


# Click one ``menuitemradio`` by identity. ``target.index`` is where the row
# was read; the click lands only when that element still carries the row's
# own and full label, so a re-render between read and click cannot move the
# click onto another model. ``scoped`` limits the search to the first
# ``role=menu`` (the /code flyout). Returns true only after a verified click.
CLICK_RADIO_IDENTITY_JS = """(target) => {
  const root = target.scoped ? document.querySelector('[role="menu"]') : document;
  if (!root) return false;
  function ownLabel(el) {
    const aria = (el.getAttribute('aria-label') || '').trim();
    if (aria) return aria;
    const clone = el.cloneNode(true);
    clone.querySelectorAll('[role="menuitemradio"]').forEach((n) => n.remove());
    const raw = (clone.innerText || clone.textContent || '').trim();
    return raw.split(/\\n/).map((s) => s.trim()).filter(Boolean)[0] || '';
  }
  const radios = [...root.querySelectorAll('[role="menuitemradio"]')];
  const el = radios[target.index];
  if (!el) return false;
  const full = ((el.getAttribute('aria-label') || el.textContent || '')).trim();
  if (ownLabel(el) !== target.own || full !== target.full) return false;
  el.click();
  return true;
}"""

RowsFn = Callable[[], Awaitable[list[dict[str, str]]]]
PickFn = Callable[[list[dict[str, str]]], int | None]


async def click_radio_by_identity(
    page,
    *,
    read_rows: RowsFn,
    pick: PickFn,
    scoped: bool = False,
    initial_rows: list[dict[str, str]] | None = None,
    deadline_ms: int = PICKER_STEP_DEADLINE_MS,
    interval_ms: int = PICKER_POLL_INTERVAL_MS,
) -> tuple[dict[str, str] | None, PollResult]:
    """Click the radio ``pick(rows)`` names, verified by its label at click time.

    The click script re-reads the element at the chosen index and clicks only
    when it still carries the picked row's own and full label. A mismatch (the
    menu re-rendered) is unknown: the rows are read again and the target is
    picked again, until ``deadline_ms``. Never clicks by a stale index.

    Returns ``(row, poll)``: the clicked row, or ``None`` when the first read
    names no target, the identity never held (``radio_identity_mismatch``),
    or the click itself did not answer (not retried here: it may have landed;
    ``select_from_ui`` may re-open and re-click the same radio, which is
    idempotent and still verified by the polled chip).
    """
    start = time.monotonic()
    attempts = 0
    mismatched = False
    last_error: str | None = None
    rows = initial_rows

    def _result(ok: bool, clicks: int) -> PollResult:
        return PollResult(ok, _elapsed_ms(start), attempts, clicks, last_error)

    while True:
        attempts += 1
        if rows is None:
            try:
                rows = list(await read_rows() or [])
            except Exception as exc:
                last_error = _error_text(exc)
                rows = []
        index = pick(rows) if rows else None
        if index is not None and 0 <= index < len(rows):
            row = rows[index]
            target = {
                "index": index,
                "own": str(row.get("own") or ""),
                "full": str(row.get("full") or ""),
                "scoped": scoped,
            }
            try:
                clicked = await bounded(
                    page.evaluate(CLICK_RADIO_IDENTITY_JS, target),
                    timeout_ms=PICKER_CLICK_TIMEOUT_MS,
                    what="radio_click",
                )
            except Exception as exc:
                last_error = _error_text(exc)
                return None, _result(False, 0)
            if clicked is True:
                return dict(row), _result(True, 1)
            mismatched = True
            last_error = "radio_identity_mismatch"
        elif not mismatched:
            return None, _result(False, 0)
        if _elapsed_ms(start) >= deadline_ms:
            return None, _result(False, 0)
        rows = None
        await page.wait_for_timeout(
            min(interval_ms, max(deadline_ms - _elapsed_ms(start), 0))
        )


async def close_menus_on_failure(page, body: dict) -> dict:
    """Close picker menus before a failure return; ``menu_closed`` says if they did."""
    close = await close_menus_step(page)
    out = dict(body)
    out["menu_closed"] = close.ok
    if not close.ok:
        out["menu_close_error"] = close.last_error or "menu_close_failed"
    return out


async def poll_label(
    page,
    *,
    read: LabelFn,
    accept: Callable[[str], bool],
    deadline_ms: int = PICKER_STEP_DEADLINE_MS,
    interval_ms: int = PICKER_POLL_INTERVAL_MS,
) -> LabelPoll:
    """Poll a chip label until ``accept(label)``: the end state of a selection.

    Each read is bounded. The result carries the last non-empty label read,
    so callers decide on what the poll saw instead of reading again.
    """
    seen = ""

    async def _ready() -> bool:
        nonlocal seen
        label = str(await bounded(read(), what="chip_label") or "").strip()
        if label:
            seen = label
        return bool(label) and bool(accept(label))

    poll = await poll_step(
        page,
        ready=_ready,
        act=None,
        max_acts=0,
        deadline_ms=deadline_ms,
        interval_ms=interval_ms,
    )
    return LabelPoll(poll.ok, seen, poll)


async def safe_field(name: str, coro: Awaitable[Any]) -> tuple[Any, list[str]]:
    """Bounded evidence read: ``(value, [])`` or ``(None, [error])``."""
    try:
        return await bounded(coro, what=name), []
    except Exception as exc:
        return None, [f"{name}: {_error_text(exc)}"]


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
        count = await locator_count(locator, what="trigger_count")
    except Exception as exc:
        return None, None, [f"trigger_count: {_error_text(exc)}"]
    if count <= 0:
        return 0, False, errors
    try:
        visible = bool(
            await bounded(locator.first.is_visible(), what="trigger_visible")
        )
    except Exception as exc:
        errors.append(f"trigger_visible: {_error_text(exc)}")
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
