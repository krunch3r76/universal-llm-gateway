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
    select_no_attest_status,
)
from claude_bundles.chat_picker_poll import (
    PICKER_CLICK_TIMEOUT_MS,
    PICKER_HOVER_REVEAL_MS,
    PICKER_POLL_INTERVAL_MS,
    PICKER_STEP_DEADLINE_MS,
    PollResult,
    bounded,
    close_menus_on_failure,
    close_menus_step,
    collect_chat_picker_failure_evidence,
    locator_count,
    menu_content_grew,
    merge_poll_failure,
    open_toggle_step,
    poll_step,
    safe_locator_click,
    trigger_open_state,
)
from claude_bundles.compose_chip_probe import collect_effort_candidates

_EFFORT_ROW = re.compile(r"\bEffort\b", re.I)
_EFFORT_TRIGGER_POLL_MS = PICKER_POLL_INTERVAL_MS


def _effort_option_pattern(label: str) -> re.Pattern[str]:
    """Match flyout option text plus an optional trailing subtitle.

    ``High\\nDefault`` (a:31534) and ``Max\\n1.5x or more usage`` (a:31708)
    share one shape: rung name, then optional whitespace/newline + rest.
    ``^`` keeps Extra High from matching the High radio.
    """
    return re.compile(rf"^{re.escape(label)}(?:\s+.+)?$", re.I)


async def _count(locator) -> int:
    return await locator_count(locator) if locator is not None else 0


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


async def _effort_trigger_poll(page):
    """Poll for the Effort trigger. Returns ``(locator, via, poll)``."""
    found: list = [None, None]

    async def _ready() -> bool:
        found[0], found[1] = await _find_effort_trigger(page)
        return found[0] is not None

    poll = await poll_step(
        page,
        ready=_ready,
        act=None,
        max_acts=0,
        deadline_ms=PICKER_STEP_DEADLINE_MS,
        interval_ms=_EFFORT_TRIGGER_POLL_MS,
    )
    if poll.ok:
        return found[0], found[1], poll
    return None, None, poll


async def _effort_trigger(page):
    """Legacy testid, else the Cowork/Chat ``Effort`` menuitem (a:31119).

    Polls until deadline — flyout trigger row can mount after family radios.
    """
    trigger, via, _poll = await _effort_trigger_poll(page)
    return trigger, via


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
    await bounded(
        loc.hover(force=True, timeout=PICKER_CLICK_TIMEOUT_MS),
        timeout_ms=PICKER_CLICK_TIMEOUT_MS + 100,
        what="hover",
    )


async def _open_effort_flyout(page, trigger) -> str | None:
    """Hover, poll for the flyout, then click only if it stayed closed (a:31708).

    The hover is an act with its own end-state poll (``PICKER_HOVER_REVEAL_MS``;
    live reveal is about 140 ms). The click runs under ``open_toggle_step``,
    so it never lands on a flyout that is open or still mounting.
    """
    first = trigger.first
    flyout_present = await menu_content_grew(page)

    async def _radios_visible() -> bool:
        return await _any_effort_radio_visible(page)

    try:
        await _safe_hover(first)
    except Exception:
        pass
    reveal = await poll_step(
        page,
        ready=_radios_visible,
        act=None,
        max_acts=0,
        deadline_ms=PICKER_HOVER_REVEAL_MS,
        interval_ms=_EFFORT_TRIGGER_POLL_MS,
    )
    if reveal.ok:
        return "hover"

    async def _trigger_state() -> bool | None:
        return await trigger_open_state(trigger)

    async def _hover_click() -> None:
        await _safe_hover(first)
        await safe_locator_click(trigger)

    poll = await open_toggle_step(
        page,
        is_ready=_radios_visible,
        trigger_state=_trigger_state,
        content_present=flyout_present,
        click=_hover_click,
        interval_ms=_EFFORT_TRIGGER_POLL_MS,
    )
    if poll.ok:
        return "click" if poll.act_clicks else "hover"
    return None


async def _poll_effort_option(page, key: str, testid: str, *, deadline_ms: int):
    """Wait for the flyout option. Returns ``(locator, via, poll)``."""
    found: list = [None, None]

    async def _ready() -> bool:
        found[0], found[1] = await _effort_option(page, key, testid)
        return found[0] is not None

    poll = await poll_step(
        page,
        ready=_ready,
        act=None,
        max_acts=0,
        deadline_ms=deadline_ms,
        interval_ms=_EFFORT_TRIGGER_POLL_MS,
    )
    if poll.ok:
        return found[0], found[1], poll
    return None, None, poll


async def _effort_failure_body(
    page, *, step: str, poll: PollResult, extra: dict | None = None
) -> dict:
    """Failure body with the failing poll's real stats and DOM evidence."""
    body: dict = {"ok": False, "step": step}
    if extra:
        body.update(extra)
    evidence = await collect_chat_picker_failure_evidence(page)
    return merge_poll_failure(body, poll, evidence)


async def set_effort(page, level: str) -> dict:
    """Click a Thinking Effort option in the open model-picker submenu.

    Prefers ``effort-menu-trigger`` / ``effort-option-*``. On miss, hovers the
    Effort row (nested flyout) and clicks only if radios are still absent,
    then Low/Medium/High/Extra/Max. Does not click family radios.

    Returns once the option is clicked. The chip is the end state of that
    click; ``_apply_effort`` polls it before the menu closes. Failure returns
    leave menus open; the caller closes them (``_apply_effort`` does).
    """
    key = (level or "").strip().lower()
    testid = _effort_testid(key)
    if not testid:
        return {"ok": False, "step": "effort_unknown", "requested": level}

    trigger, trigger_via, trigger_poll = await _effort_trigger_poll(page)
    if trigger is None:
        return await _effort_failure_body(
            page, step="effort_trigger_missing", poll=trigger_poll
        )
    flyout_via = await _open_effort_flyout(page, trigger)
    # A flyout that did not open already spent its deadline on the radios:
    # one short look for a non-radio option, not a second full wait.
    opt, option_via, option_poll = await _poll_effort_option(
        page,
        key,
        testid,
        deadline_ms=PICKER_STEP_DEADLINE_MS if flyout_via else PICKER_HOVER_REVEAL_MS,
    )
    option_extra = {"testid": testid, "flyout_via": flyout_via}
    if opt is None:
        return await _effort_failure_body(
            page, step="effort_option_missing", poll=option_poll, extra=option_extra
        )
    try:
        await safe_locator_click(opt)
    except Exception as exc:
        return await _effort_failure_body(
            page,
            step="effort_option_missing",
            poll=option_poll,
            extra={**option_extra, "click_error": str(exc) or type(exc).__name__},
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


async def _apply_effort(
    page, effort: str, *, matched: str | None, requested: str
) -> dict:
    """Reopen the picker, click the effort option, poll the chip, then close.

    On success the dict carries ``settle`` (``LabelPoll``): whether the chip
    showed ``requested`` at ``effort`` before the menu was closed.
    """
    from claude_bundles.chat_model_select import (
        _open_picker,
        _read_chip,
        _settle_chip,
    )

    await close_menus_step(page)
    await _open_picker(page)
    effort_result = await set_effort(page, effort)
    if not effort_result.get("ok"):
        body = {
            "ok": False,
            "step": "effort_failed",
            "after": await _read_chip(page),
            "effort": effort_result,
            "matched": matched,
            # a:31333 — full DOM census on failure so a recurrence is
            # diagnosable from the failure dump alone, not another live census.
            "candidates": await collect_effort_candidates(page),
        }
        # The census reads the open menus; then they are closed (B3).
        return await close_menus_on_failure(page, body)
    settle = await _settle_chip(
        page,
        lambda label: label_satisfies_request(requested, label, effort=effort),
    )
    applied = {"ok": True, "effort": effort_result, "settle": settle}
    if settle.ok:
        await close_menus_step(page)
        return applied
    # Chip never settled: the caller fails, so keep the close result (B1).
    return await close_menus_on_failure(page, applied)


async def _recover_failure_envelope(
    page,
    *,
    before: str,
    matched: str | None,
    available: list,
    inner_effort: dict | None,
) -> dict:
    """Honest recover-miss dump: keep the real inner step + candidates (a:31534).

    The census reads the open menus; then they are closed (B3).
    """
    body = {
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
    return await close_menus_on_failure(page, body)


async def _current_label(page) -> str:
    from claude_bundles.chat_model_select import _read_chip

    return await _read_chip(page)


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
        _settle_chip,
        list_picker_radios,
    )

    await close_menus_step(page)
    await _open_picker(page)
    if family_nested_in_more_models(family):
        await _expand_more_models(page)
    try:
        available = await list_picker_radios(page)
    except Exception:
        available = []
    qualified = match_effort_qualified_radio(family, available, effort=effort)
    if not qualified or await _click_radio_named(page, qualified) is None:
        return await _recover_failure_envelope(
            page,
            before=before,
            matched=matched,
            available=available,
            inner_effort=inner_effort,
        )
    settle = await _settle_chip(
        page,
        lambda label: label_satisfies_request(requested, label, effort=effort),
    )
    await close_menus_step(page)
    if settle.ok:
        return {
            "ok": True,
            "step": "recovered_via_qualified_radio",
            "effort": {
                "ok": True,
                "step": "effort_set_via_qualified_radio",
                "level": effort,
            },
            "current_model": settle.label,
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
    after_click: str,
    path: str = "discover",
    available: list[str] | None = None,
) -> tuple[dict | None, dict | None]:
    """Apply ``effort`` after the model radio click settled on ``after_click``.

    ``after_click`` is the chip label the selection poll read. When it already
    attests the effort the submenu is skipped (a:30693). When the effort
    option was clicked and the chip never showed it, the error is the
    ``select_no_attest`` status with the poll's stats; ``path`` and
    ``available`` only fill that status.
    """
    if not effort:
        return None, None
    if label_satisfies_request(requested, after_click, effort=effort):
        await close_menus_step(page)
        return (
            {
                "ok": True,
                "step": "effort_already_on_label",
                "level": effort,
                "current_model": after_click,
            },
            None,
        )
    applied = await _apply_effort(page, effort, matched=matched, requested=requested)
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
    settle = applied.get("settle")
    if settle is not None and not settle.ok:
        status = select_no_attest_status(
            requested=requested,
            before=before,
            after=settle.label,
            matched=matched,
            path=path,
            available=available,
            effort=applied.get("effort"),
        )
        for key in ("menu_closed", "menu_close_error"):
            if key in applied:
                status[key] = applied[key]
        evidence = await collect_chat_picker_failure_evidence(page)
        return None, merge_poll_failure(status, settle.poll, evidence)
    return applied.get("effort"), None
