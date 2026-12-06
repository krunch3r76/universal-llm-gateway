"""Playwright effort submenu helpers and Cowork qualified-radio recovery for CDP picker.

Callers include ``chat_model_select.select_from_ui`` and ``_effort_after_click``.
Invariant: ``set_effort`` stays submenu-only and never clicks Cowork effort-qualified radios.

a:31333 (2026-08-29): PUA on the Opus row is benign; ``_effort_trigger`` polls.

a:31534 (2026-08-31): High-after-Max is an *option* miss, not a missing Effort
row. Family-click lands Opus on Max; the flyout High radio is ``High\\nDefault``
(no ``data-testid``). ``^High\\b`` as a full-string match misses that text, and
recover then *lied* ``effort_trigger_missing`` while dropping ``candidates``.
``_effort_option`` now matches High + optional Default subtitle (including a
newline) and polls after the trigger click; recover keeps the real inner
``effort_*`` step and attaches ``collect_effort_candidates``.

a:31708 (2026-08-31): Fable Max is a nested Effort flyout (``Effort High >``),
not a missing product rung. Hover the Effort row before click so Extra/Max
mount; skip click when radios are already visible (parent click can toggle
the flyout shut). Option text allows any trailing subtitle — Max is
``Max\\n1.5x or more usage``, not ``Default``.
"""

from __future__ import annotations

import re

from effort_vocabulary import PICKER_LADDER
from effort_vocabulary import to_picker_label as _effort_label
from effort_vocabulary import to_testid as _effort_testid

from claude_bundles.chat_model_match import (
    family_nested_in_more_models,
    label_satisfies_request,
    match_effort_qualified_radio,
    parse_model_request,
)
from claude_bundles.chat_picker_poll import (
    PICKER_MENU_OPEN_MAX_CLICKS,
    PICKER_POLL_INTERVAL_MS,
    PICKER_STEP_DEADLINE_MS,
    build_step_failure_evidence,
    chat_dropdown_trigger_evidence,
    poll_step,
)
from claude_bundles.compose_chip_probe import collect_effort_candidates

_EFFORT_ROW = re.compile(r"\bEffort\b", re.I)
_EFFORT_TRIGGER_RETRIES = 3
_EFFORT_TRIGGER_POLL_MS = PICKER_POLL_INTERVAL_MS


def _effort_option_pattern(label: str) -> re.Pattern[str]:
    """Match flyout option text plus an optional trailing subtitle.

    ``High\\nDefault`` (a:31534) and ``Max\\n1.5x or more usage`` (a:31708)
    share one shape: rung name, then optional whitespace/newline + rest.
    ``^`` keeps Extra High from matching the High radio.
    """
    return re.compile(rf"^{re.escape(label)}(?:\s+.+)?$", re.I)


async def _count(locator) -> int:
    return int(await locator.count()) if locator is not None else 0


async def _find_effort_trigger(page):
    testid = page.locator('[data-testid="effort-menu-trigger"]')
    if await _count(testid):
        return testid, "testid"
    row = page.locator("[role=menuitem]").filter(has_text=_EFFORT_ROW)
    if await _count(row):
        return row, "menuitem"
    named = page.get_by_role("menuitem", name=_EFFORT_ROW)
    if await _count(named):
        return named, "menuitem-name"
    return None, None


async def _effort_trigger(page):
    """Legacy testid, else the Cowork/Chat ``Effort`` menuitem (a:31119).

    Polls until deadline — flyout trigger row can mount after family radios.
    """
    import time

    start = time.monotonic()
    while (time.monotonic() - start) * 1000 < PICKER_STEP_DEADLINE_MS:
        found = await _find_effort_trigger(page)
        if found[0] is not None:
            return found
        await page.wait_for_timeout(_EFFORT_TRIGGER_POLL_MS)
    return None, None


async def _effort_radio(page, key: str, testid: str):
    """Testid or ``menuitemradio`` only — never the Effort parent menuitem."""
    by_id = page.locator(f'[data-testid="{testid}"]')
    if await _count(by_id):
        return by_id, "testid"
    label = _effort_label(key)
    if not label:
        return None, None
    pat = _effort_option_pattern(label)
    radio = page.locator("[role=menuitemradio]").filter(has_text=pat)
    if await _count(radio):
        return radio, "label-radio"
    named_radio = page.get_by_role("menuitemradio", name=pat)
    if await _count(named_radio):
        return named_radio, "label-radio-name"
    return None, None


async def _effort_option(page, key: str, testid: str):
    """Legacy ``effort-option-*``, else flyout label Low/Medium/High/Extra/Max."""
    radio, via = await _effort_radio(page, key, testid)
    if radio is not None:
        return radio, via
    label = _effort_label(key)
    if not label:
        return None, None
    pat = _effort_option_pattern(label)
    item = page.locator("[role=menuitem]").filter(has_text=pat)
    if await _count(item):
        return item, "label-item"
    named = page.get_by_role("menuitem", name=pat)
    if await _count(named):
        return named, "label-name"
    return None, None


async def _any_effort_radio_visible(page) -> bool:
    """True when any Low/Medium/High/Extra/Max flyout radio is in the DOM."""
    for key in PICKER_LADDER:
        testid = _effort_testid(key)
        if not testid:
            continue
        opt, _ = await _effort_radio(page, key, testid)
        if opt is not None:
            return True
    return False


async def _safe_hover(loc) -> None:
    """Hover the Effort row so a nested flyout can mount (a:31708)."""
    target = getattr(loc, "first", loc)
    await target.hover(force=True)


async def _open_effort_flyout(page, trigger) -> str | None:
    """Hover, then click only if flyout radios are still absent (a:31708)."""
    first = trigger.first
    await _safe_hover(first)
    if await _any_effort_radio_visible(page):
        return "hover"

    async def _radios_visible() -> bool:
        return await _any_effort_radio_visible(page)

    async def _hover_or_click(attempt: int) -> None:
        if attempt > 0:
            await _safe_hover(first)
        await first.click(force=True)

    poll = await poll_step(
        page,
        ready=_radios_visible,
        act=_hover_or_click,
        deadline_ms=PICKER_STEP_DEADLINE_MS,
        interval_ms=_EFFORT_TRIGGER_POLL_MS,
        max_acts=PICKER_MENU_OPEN_MAX_CLICKS,
    )
    if poll.ok:
        return "click"
    return None


async def _poll_effort_option(page, key: str, testid: str):
    """Wait for the flyout radio after the Effort flyout is open."""
    holder: list[tuple[object, str] | None] = [(None, None)]

    async def _ready() -> bool:
        opt, via = await _effort_option(page, key, testid)
        if opt is not None:
            holder[0] = (opt, via)
            return True
        return False

    poll = await poll_step(
        page,
        ready=_ready,
        act=None,
        max_acts=0,
        deadline_ms=PICKER_STEP_DEADLINE_MS,
        interval_ms=_EFFORT_TRIGGER_POLL_MS,
    )
    if poll.ok:
        return holder[0]
    return None, None


async def _effort_failure_body(page, *, step: str, extra: dict | None = None) -> dict:
    from claude_bundles.chat_model_select import current_model_label

    chip = await current_model_label(page)
    trigger = await chat_dropdown_trigger_evidence(page)
    evidence = await build_step_failure_evidence(
        page, chip_label=chip, trigger_evidence=trigger
    )
    body: dict = {"ok": False, "step": step}
    if extra:
        body.update(extra)
    body.update(evidence)
    body.setdefault("elapsed_ms", PICKER_STEP_DEADLINE_MS)
    body.setdefault("attempts", 0)
    return body


async def set_effort(page, level: str) -> dict:
    """Set Thinking Effort via the open model-picker submenu.

    Prefers ``effort-menu-trigger`` / ``effort-option-*``. On miss, hovers the
    Effort row (nested flyout) and clicks only if radios are still absent,
    then Low/Medium/High/Extra/Max. Does not click family radios.
    """
    key = (level or "").strip().lower()
    testid = _effort_testid(key)
    if not testid:
        return {"ok": False, "step": "effort_unknown", "requested": level}

    trigger, trigger_via = await _effort_trigger(page)
    if trigger is None:
        return await _effort_failure_body(page, step="effort_trigger_missing")
    flyout_via = await _open_effort_flyout(page, trigger)
    opt, option_via = await _poll_effort_option(page, key, testid)
    if opt is None:
        return await _effort_failure_body(
            page,
            step="effort_option_missing",
            extra={"testid": testid, "flyout_via": flyout_via},
        )
    await opt.first.click(force=True)

    async def _chip_attests() -> bool:
        from claude_bundles.chat_model_select import current_model_label

        label = (await current_model_label(page)).strip()
        if not label:
            return True
        return _effort_label(key).lower() in label.lower()

    await poll_step(
        page,
        ready=_chip_attests,
        act=None,
        max_acts=0,
        deadline_ms=PICKER_STEP_DEADLINE_MS,
    )
    return {
        "ok": True,
        "step": "effort_set",
        "level": key,
        "testid": testid,
        "trigger_via": trigger_via,
        "option_via": option_via,
        "flyout_via": flyout_via,
    }


async def _apply_effort(page, effort: str, *, matched: str | None) -> dict:
    from claude_bundles.chat_model_select import _open_picker, current_model_label

    await page.keyboard.press("Escape")
    await page.wait_for_timeout(300)
    await _open_picker(page)
    effort_result = await set_effort(page, effort)
    if not effort_result.get("ok"):
        after = await current_model_label(page)
        return {
            "ok": False,
            "step": "effort_failed",
            "after": after,
            "effort": effort_result,
            "matched": matched,
            # a:31333 — full DOM census on failure so a recurrence is
            # diagnosable from the failure dump alone, not another live census.
            "candidates": await collect_effort_candidates(page),
        }
    await page.keyboard.press("Escape")
    await page.wait_for_timeout(400)
    return {"ok": True, "effort": effort_result}


async def _recover_failure_envelope(
    page,
    *,
    before: str,
    matched: str | None,
    available: list,
    inner_effort: dict | None,
) -> dict:
    """Honest recover-miss dump: keep the real inner step + candidates (a:31534)."""
    return {
        "ok": False,
        "step": "effort_failed",
        "after": await _current_label(page),
        "effort": inner_effort
        or {"ok": False, "step": "effort_qualified_radio_missing"},
        "matched": matched,
        "before": before,
        "available_models": available,
        "candidates": await collect_effort_candidates(page),
    }


async def _current_label(page) -> str:
    from claude_bundles.chat_model_select import current_model_label

    return await current_model_label(page)


async def _recover_effort_via_qualified_radio(
    page,
    *,
    family: str,
    effort: str,
    requested: str,
    before: str,
    matched: str | None,
    inner_effort: dict | None = None,
) -> dict:
    from claude_bundles.chat_model_select import (
        _click_radio_named,
        _expand_more_models,
        _open_picker,
        current_model_label,
        list_picker_radios,
    )

    await page.keyboard.press("Escape")
    await page.wait_for_timeout(300)
    await _open_picker(page)
    if family_nested_in_more_models(family):
        await _expand_more_models(page)
    available = await list_picker_radios(page)
    qualified = match_effort_qualified_radio(family, available, effort=effort)
    if not qualified or await _click_radio_named(page, qualified) is None:
        return await _recover_failure_envelope(
            page,
            before=before,
            matched=matched,
            available=available,
            inner_effort=inner_effort,
        )
    await page.keyboard.press("Escape")
    await page.wait_for_timeout(400)
    after = await current_model_label(page)
    if label_satisfies_request(requested, after, effort=effort):
        return {
            "ok": True,
            "step": "recovered_via_qualified_radio",
            "effort": {
                "ok": True,
                "step": "effort_set_via_qualified_radio",
                "level": effort,
            },
            "current_model": after,
            "matched": qualified,
            "available_models": available,
        }
    return await _recover_failure_envelope(
        page,
        before=before,
        matched=matched,
        available=available,
        inner_effort=inner_effort,
    )


async def _effort_after_click(
    page,
    *,
    requested: str,
    effort: str | None,
    matched: str | None,
    before: str,
) -> tuple[dict | None, dict | None]:
    """Skip the effort submenu when the dropdown already attests it (a:30693)."""
    from claude_bundles.chat_model_select import current_model_label

    if not effort:
        return None, None
    await page.keyboard.press("Escape")
    await page.wait_for_timeout(300)
    after_click = await current_model_label(page)
    if label_satisfies_request(requested, after_click, effort=effort):
        return (
            {
                "ok": True,
                "step": "effort_already_on_label",
                "level": effort,
                "current_model": after_click,
            },
            None,
        )
    applied = await _apply_effort(page, effort, matched=matched)
    if not applied.get("ok"):
        effort_step = applied.get("effort", {}).get("step")
        if effort_step in {"effort_trigger_missing", "effort_option_missing"}:
            family, _ = parse_model_request(requested)
            recover = await _recover_effort_via_qualified_radio(
                page,
                family=family,
                effort=effort,
                requested=requested,
                before=before,
                matched=matched,
                inner_effort=applied.get("effort")
                if isinstance(applied.get("effort"), dict)
                else None,
            )
            if recover.get("ok"):
                return recover, None
            if applied.get("candidates") and not recover.get("candidates"):
                recover["candidates"] = applied["candidates"]
            inner = applied.get("effort")
            if isinstance(inner, dict) and inner.get("step"):
                recover["effort"] = inner
            return None, recover
        applied["before"] = before
        return None, applied
    return applied.get("effort"), None
