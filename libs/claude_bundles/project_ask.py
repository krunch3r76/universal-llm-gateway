"""Thin CDP sealed-ask against a Cowork Project (disposable subagent).

Hot path (agent-bus:4917 / 5129 pivot):
  sealed prompt → fresh Project chat → wait → scrape → optional delete
  → caller writes cortex sidecar + continuity (bus optional).

Uses the authenticated ``claude-ai-chrome-profile`` on Jupiter CDP.
"""

from __future__ import annotations

import ast
import hashlib
import logging
import re
import time
from collections.abc import Awaitable, Callable
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import urlparse

from durable_io.atomic import durable_write_text
from implement_admission.closeout_helpers import cortex_files_root

if TYPE_CHECKING:
    from playwright.async_api import Page

from chat_harvest.chrome import strip_chrome

from claude_bundles.chat_model_match import (
    family_attested,
    index_for_named_radio,
    match_model_request,
    normalize_picker_request,
    prefer_model_name_index,
    radio_own_name,
    sealed_ask_default_effort,
)
from claude_bundles.chat_model_select import (
    current_model_label,
    label_satisfies_request,
    parse_model_request,
    picker_attests_request,
    select_model,
)
from claude_bundles.chat_picker_poll import (
    PICKER_CLICK_TIMEOUT_MS,
    PICKER_HOVER_REVEAL_MS,
    PICKER_POLL_INTERVAL_MS,
    PICKER_STEP_DEADLINE_MS,
    PollResult,
    bounded,
    build_step_failure_evidence,
    click_radio_by_identity,
    close_menus_on_failure,
    close_menus_step,
    locator_count,
    locator_trigger_evidence,
    menu_content_count,
    merge_poll_failure,
    open_toggle_step,
    poll_label,
    poll_step,
    safe_field,
    safe_locator_click,
    trigger_open_state,
)
from claude_bundles.chat_reply_wait import (
    HarvestIncompleteError,
    harvest_assistant,
    wait_assistant_reply,
)
from claude_bundles.chat_session_hygiene import (
    delete_chat_if_active,
    goto_fresh_compose,
    in_active_chat,
    pick_chat_page,
)
from claude_bundles.compose_attest import (
    _claude_ai_host,
    approval_mode_chip,
    await_compose_attest,
    compose_mode_fingerprint,
    dispatch_approval_refuse_reason,
    resolve_submit_strategy,
)
from claude_bundles.cowork_output_download import (
    ExpectedSize,
    HarvestProvenance,
    HarvestSource,
    OutputDownloadError,
    cortex_files_root_from_env,
    resolve_harvest_body,
)
from claude_bundles.project_chrome import project_url
from claude_bundles.reply_anchor import ReplyAnchor, anchor_marker
from claude_bundles.skills_ui_panel import DEFAULT_CDP_URL, connect_cdp

logger = logging.getLogger(__name__)

_THINKING_LINE = re.compile(
    r"^(Thinking about .+|Thinking\b.*)$",
    re.I | re.M,
)
_EXECUTION_ID_LINE = re.compile(r"^- execution_id: `([^`]+)`", re.M)


class HarvestArchiveError(RuntimeError):
    """Raised when ``archive_harvest`` refuses to overwrite mismatched on-disk bytes.

    Mapped to ``ok=false`` terminal by callers — may leave correct rich bytes on
    disk without clobbering them with a thinner harvest body.
    """


def strip_thinking_prefix(body: str) -> str:
    """Drop extended-thinking chrome lines that pollute harvest (dogfood 4917)."""
    text = (body or "").strip()
    if not text:
        return ""
    cleaned = _THINKING_LINE.sub("", text)
    return re.sub(r"\n{3,}", "\n\n", cleaned).strip()


def finalize_scrape_body(body: str) -> str:
    """Thinking-prefix then Cowork chrome — archive/bus body, not wait polls."""
    return strip_chrome(strip_thinking_prefix(body))


@dataclass(frozen=True)
class ProjectAskResult:
    ok: bool
    body: str
    url: str
    project_uuid: str
    project_url: str
    model: dict[str, Any]
    body_len: int
    delete_after: dict[str, Any] | None
    error: str | None = None
    archive_uri: str | None = None
    attested_model: str | None = None
    harvest_provenance: HarvestProvenance | None = None
    artifact_cards: tuple[dict[str, str], ...] = ()
    artifact_cards_unresolved: bool = False

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


def artifact_cards_from_state(state: dict[str, Any]) -> list[dict[str, str]]:
    """Normalize ``artifact_cards`` from a ``HARVEST_JS`` / harvest_assistant sample."""
    raw = state.get("artifact_cards") or []
    cards: list[dict[str, str]] = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        title = str(item.get("title") or "").strip()
        kind = str(item.get("kind") or "MD").strip() or "MD"
        if title:
            cards.append({"title": title, "kind": kind})
    return cards


def _effort_token_from_code_toolbar(label: str) -> str | None:
    """Parse effort word from /code toolbar ``Model: … Medium`` (R24 Effort submenu)."""
    tail = (label or "").split(":", 1)[-1].lower()
    for tok in ("extra", "max", "high", "medium", "low"):
        if re.search(rf"\b{re.escape(tok)}\b", tail):
            return tok
    return None


def _code_menu_family_for_match(family: str) -> str:
    """Map wire families like ``sonnet-5-5`` to menu dots ``sonnet-5.5`` for UI labels."""
    fam = (family or "").strip().lower()
    m = re.match(r"^(.*)-(\d+)-(\d+)$", fam)
    if m:
        return f"{m.group(1)}-{m.group(2)}.{m.group(3)}"
    return fam


def _code_surface_normalize_request(requested: str) -> tuple[str, str | None, str]:
    """Return ``(verify_req, parsed_effort, menu_family)`` for /code attestation."""
    req = normalize_picker_request(requested or "")
    family, parsed_effort = parse_model_request(req)
    menu_family = _code_menu_family_for_match(family)
    verify_req = f"{menu_family}-{parsed_effort}" if parsed_effort else menu_family
    return verify_req, parsed_effort, menu_family


def _code_surface_check_effort(
    *,
    menu_family: str,
    parsed_effort: str | None,
    label: str,
) -> str | None:
    """Effort for ``label_satisfies_request``: explicit request wins, else toolbar, else sealed default."""
    if parsed_effort is not None:
        return parsed_effort
    toolbar = _effort_token_from_code_toolbar(label)
    if toolbar is not None:
        return toolbar
    return sealed_ask_default_effort(menu_family)


def _code_surface_label_unreadable(label: str | None) -> bool:
    """True when a /code label is empty or the compose ``unknown`` sentinel."""
    text = (label or "").strip()
    return not text or text.lower() == "unknown"


def _assert_code_surface_model_before_send(
    requested: str, model_info: dict[str, Any]
) -> None:
    """Fail closed on /code when the page model label does not match the request.

    Runs after ``code_surface_page_model`` and before ``send_prompt`` so a mismatch
    does not burn a full generation (friction:40648 / trial-4).

    Unreadable labels (empty or the compose ``unknown`` sentinel) defer to post-harvest
    ``_attest_model``, matching its soft ``None`` when no label is available.
    """
    label = (
        model_info.get("model_ran") or model_info.get("current_model") or ""
    ).strip()
    if not label or label.lower() == "unknown":
        return
    verify_req, parsed_effort, menu_family = _code_surface_normalize_request(requested)
    check_effort = _code_surface_check_effort(
        menu_family=menu_family, parsed_effort=parsed_effort, label=label
    )
    if not label_satisfies_request(verify_req, label, effort=check_effort):
        raise RuntimeError(
            f"model attestation mismatch: wanted {verify_req!r}, got {label!r}"
        )


def _attest_model(
    requested: str, state: dict[str, Any], selected: dict[str, Any]
) -> str | None:
    """Return attested label or None if mismatch against requested model.

    Uses the same UI-pattern matcher as ``select_model`` (friction a24692) —
    not a hardcoded family allowlist.
    """
    label = (state.get("model_label") or selected.get("current_model") or "").strip()
    if not label:
        return None
    verify_req, parsed_effort, menu_family = _code_surface_normalize_request(requested)
    check_effort = _code_surface_check_effort(
        menu_family=menu_family, parsed_effort=parsed_effort, label=label
    )
    if not label_satisfies_request(verify_req, label, effort=check_effort):
        raise RuntimeError(
            f"model attestation mismatch: wanted {verify_req!r}, got {label!r}"
        )
    return label


def read_archive_execution_id(archive_path: str) -> str | None:
    """Return execution_id stamped in an existing harvest file, if any."""
    path = Path(archive_path)
    if not path.is_file():
        return None
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return None
    match = _EXECUTION_ID_LINE.search(text)
    return match.group(1) if match else None


def read_archive_failure_error(full_text: str) -> str | None:
    """Return the archived error when the header marks ``outcome: failed``.

    Scans only metadata above ``## Body``. Returns ``None`` for success archives.
    """
    head = full_text
    marker = "## Body\n\n"
    idx = full_text.find(marker)
    if idx >= 0:
        head = full_text[:idx]
    if "- outcome: failed" not in head:
        return None
    match = re.search(r"- error:\s*(.+)", head)
    if not match:
        return ""
    return match.group(1).strip()


def _archive_banner_line(key: str, value: str | None, cap: int) -> str:
    """One metadata line. Newlines and backticks cannot break the body marker."""
    if not value:
        return ""
    collapsed = re.sub(r"\s+", " ", str(value)).strip().replace("`", "'")
    if not collapsed:
        return ""
    return f"- {key}: `{collapsed[:cap]}`\n"


def _archive_body_section(full_text: str) -> str:
    marker = "## Body\n\n"
    idx = full_text.find(marker)
    if idx < 0:
        return ""
    return full_text[idx + len(marker) :]


def archive_harvest(
    *,
    body: str,
    url: str,
    project_uuid: str,
    model: dict[str, Any],
    attested_model: str | None,
    archive_path: str,
    execution_id: str | None = None,
    stargate_execution_id: str | None = None,
    artifact_cards: list[dict[str, str]] | None = None,
    artifact_cards_unresolved: bool = False,
    error_banner_text: str | None = None,
    error_banner_match: str | None = None,
    failure_error: str | None = None,
) -> str:
    """Persist raw harvest before delete. Returns cortex:// or file URI.

    Optional banner arguments are sanitized onto metadata lines above the body
    marker. They are not written into the body section. A same-execution rewrite
    with an unchanged body still passes the clobber guard.

    Raises:
        HarvestArchiveError: When *archive_path* already exists and its on-disk
            sha256 differs from the bytes about to be written without a
            same-execution body upgrade (defense-in-depth against clobber).
            Callers map this to ``ok=false`` terminal.
        RuntimeError: When *archive_path* is occupied by a foreign execution.
    """
    from datetime import UTC, datetime

    path = Path(archive_path)
    if path.is_file() and execution_id:
        existing = read_archive_execution_id(archive_path)
        if existing and existing != execution_id:
            raise RuntimeError(
                "archive path occupied by foreign execution "
                f"(existing={existing[:8]}, requested={execution_id[:8]}): "
                f"{archive_path}"
            )
        if existing is None:
            raise RuntimeError(
                f"archive path occupied without execution_id metadata: {archive_path}"
            )
    path.parent.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(UTC).isoformat()
    exec_line = f"- execution_id: `{execution_id}`\n" if execution_id else ""
    stargate = (stargate_execution_id or "").strip()
    stargate_line = f"- stargate_execution_id: `{stargate}`\n" if stargate else ""
    card_lines = ""
    if artifact_cards:
        card_lines = f"- artifact_cards: `{artifact_cards}`\n"
    card_lines += (
        f"- artifact_cards_unresolved: `{artifact_cards_unresolved}`\n"
        if artifact_cards or artifact_cards_unresolved
        else ""
    )
    banner_lines = _archive_banner_line("error_banner_text", error_banner_text, 500)
    banner_lines += _archive_banner_line("error_banner_match", error_banner_match, 120)
    failure_lines = ""
    if failure_error is not None:
        err = failure_error.replace("\n", " ").strip()
        failure_lines = f"- outcome: failed\n- error: {err}\n"
    text = (
        f"# CDP ask harvest\n\n"
        f"- archived_at: `{stamp}`\n"
        f"{exec_line}"
        f"{stargate_line}"
        f"- url: `{url}`\n"
        f"- project_uuid: `{project_uuid}`\n"
        f"- model_select: `{model}`\n"
        f"- attested_model: `{attested_model}`\n"
        f"{card_lines}"
        f"{banner_lines}"
        f"{failure_lines}\n"
        f"## Body\n\n{body}\n"
    )
    if path.is_file():
        try:
            existing_text = path.read_text(encoding="utf-8")
        except OSError:
            existing_text = ""
        existing_body = _archive_body_section(existing_text)
        if existing_body:
            stored = existing_body.rstrip("\n")
            same_body = (
                hashlib.sha256(stored.encode()).digest()
                == hashlib.sha256(body.encode()).digest()
            )
            same_exec = (
                execution_id is not None
                and read_archive_execution_id(archive_path) == execution_id
            )
            upgrade = same_exec and len(body) > len(existing_body)
            if not same_body and not upgrade:
                raise HarvestArchiveError(
                    f"archive path sha256 mismatch — refusing overwrite: {archive_path}"
                )
    durable_write_text(path, text, retain_store_root=cortex_files_root())
    resolved = str(path.resolve())
    if "/mcp-data/files/" in resolved:
        rel = resolved.split("/mcp-data/files/", 1)[1]
        return f"cortex://{rel}"
    return f"file://{resolved}"


async def find_composer(page: Page):
    """Prefer the Project chat input observed 2026-07-16."""
    preferred = page.locator('[data-testid="chat-input"]')
    if await preferred.count():
        for i in range(await preferred.count()):
            el = preferred.nth(i)
            if await el.is_visible():
                return el
    for sel in (
        "[contenteditable='true'][role='textbox']",
        "textarea[aria-label*='Prompt' i]",
        "textarea",
        "[contenteditable='true'][data-testid]",
        "[contenteditable='true']",
        "[role='textbox']",
    ):
        loc = page.locator(sel)
        for i in range(await loc.count()):
            el = loc.nth(i)
            if await el.is_visible():
                return el
    return None


_UNDELIVERED_RE = re.compile(r"undelivered=(\[[^\]]*\])")


def _undelivered_slugs(err: str) -> list[str]:
    match = _UNDELIVERED_RE.search(err)
    if not match:
        return []
    parsed = ast.literal_eval(match.group(1))
    return [str(slug) for slug in parsed]


def submit_control_names() -> tuple[str, ...]:
    """Ordered submit aria/role names for Cowork-first then Chat."""
    return ("Start task", "Send message")


async def _insert_prompt_text(
    page: Page,
    text: str,
    *,
    composer,
    stargate_execution_id: str = "",
    satellite_execution_id: str = "",
    induction_observed: list[str] | None = None,
    leading_induction: str = "",
    defer_attest: bool = False,
    attached_out: list[str] | None = None,
    typed_out: list[str] | None = None,
) -> tuple[list[str], tuple[str, ...]]:
    """Fill the composer: attach Claude skills via + menu, then paste body.

    When ``typed_out`` is provided, each ``keyboard.insert_text`` payload is
    appended in order so submit verification can use the exact typed string.

    **Canonical skill attach (operator 2026-07-26):** ``+`` → **Skills** →
    pick each Customize skill from the list. Slash-type multi-chip is broken
    (friction a25806 — only the first ``/<slug>`` binds).

    Leading ``/<slug>\\n`` lines in the sealed prompt are the **skill manifest**
    for attach (``shared_sync`` / known Claude Customize slugs only); they are
    stripped and never typed. Non-Claude / ``cursor_only`` slugs must not
    appear as slash lines (``prepend_cdp_dispatch_skills`` / ``partition_cdp_skills``)
    — if they do, attach is skipped (inline ``<skills_inline>`` carries delivery).
    Hybrid ``Use the … skill`` / ``<skills_inline>`` ride in ``rest`` via insert_text.

    Attach is **verified against the composer DOM** before the body is pasted:
    each required slug must appear as a skill chip, missing ones are re-attached,
    and the run fails closed if the page still does not show them. Gating here
    rather than after send means a partial attach costs a retry instead of a
    skill-blind turn that has to be noticed and backtracked.

    After attach, channel attest verifies every **required** slug (from the
    staging ``<!--cdp-required-skills:…-->`` authority marker, not rebuilt from
    delivery channels alone) was delivered via attach ∪ inline ∪ induction.

    ``stargate_execution_id`` / ``satellite_execution_id`` thread into the
    ``cdp.skill.delivery_attested`` payload (Stargate id under payload key
    ``execution_id`` — never swap scopes).
    """
    from claude_bundles.composer_skill_observe import attach_skills_verified
    from claude_bundles.cowork_skill_delivery import (
        SkillDeliveryError,
        attest_delivery_channels,
        combine_induction_with_body,
        extract_cdp_required_authority,
        parse_cdp_sealed_skill_channels,
    )

    required_authority = extract_cdp_required_authority(text)
    attach_slugs, inline_slugs, rest = parse_cdp_sealed_skill_channels(text)
    if required_authority is not None:
        required = required_authority
    else:
        # Legacy / non-staged prompts: no authority marker — channel union only.
        required = attach_slugs + inline_slugs
    if not required and not attach_slugs and not inline_slugs:
        payload = (
            combine_induction_with_body(leading_induction, text)
            if leading_induction
            else text
        )
        if typed_out is not None:
            typed_out.append(payload)
        await page.keyboard.insert_text(payload)
        return [], ()

    attached: list[str] = []
    click_errors: tuple[str, ...] = ()
    if attach_slugs:
        observation = await attach_skills_verified(
            page, attach_slugs, composer=composer
        )
        attached = list(observation.observed)
        click_errors = observation.click_errors
    if attached_out is not None:
        attached_out.extend(attached)
    missing: list[str] = []
    if not defer_attest:
        try:
            attest_delivery_channels(
                required,
                attached=attached,
                inlined=inline_slugs,
                induction=list(induction_observed or []),
                execution_id=str(stargate_execution_id or ""),
                satellite_execution_id=str(satellite_execution_id or ""),
            )
        except SkillDeliveryError as exc:
            err = str(exc)
            if "wrong_channel" in err or "undelivered=" not in err:
                raise
            missing = _undelivered_slugs(err)
    body = rest
    if leading_induction:
        body = combine_induction_with_body(leading_induction, rest)
    elif body and not body.startswith(("\n", "\r")):
        body = f"\n\n{body}"
    if body:
        await composer.click(force=True)
        await page.wait_for_timeout(200)
        if typed_out is not None:
            typed_out.append(body)
        await page.keyboard.insert_text(body)
    return missing, click_errors


async def _submit_composer_draft(
    page: Page,
    *,
    composer,
    draft_text: str,
    claude_surface: str | None = None,
    compose_receipt: dict | None = None,
) -> None:
    """Submit the current composer draft; fail-closed when controls are missing."""
    from claude_bundles.chat_cowork_mode import ensure_approval_auto

    surf = (claude_surface or "").strip().lower() or None
    if surf == "code":
        fp = await compose_mode_fingerprint(page)
    else:
        auto = await ensure_approval_auto(page)
        fp = auto.get("after") or await compose_mode_fingerprint(page)
    refuse = dispatch_approval_refuse_reason(fp, surface=claude_surface)
    if refuse:
        raise RuntimeError(refuse)

    strategy = resolve_submit_strategy(page.url or "", fp, surface=claude_surface)

    from claude_bundles.composer_submit import submit_composer_content

    if strategy == "live_discover":
        await submit_composer_content(page, draft_text, composer=composer)
        if surf == "code":
            from claude_bundles.composer_submit import assert_committed_user_turn

            await assert_committed_user_turn(page, draft_text, composer=composer)
    else:
        mode: str = "cowork" if fp.get("approval") else (fp.get("mode") or "chat")
        attest = await await_compose_attest(page, mode, timeout_s=4.0)  # type: ignore[arg-type]
        if not attest.get("ok"):
            raise RuntimeError(
                f"compose re-attest failed before send: mode={mode!r} "
                f"fingerprint={attest.get('fingerprint')}"
            )
        await submit_composer_content(page, draft_text, composer=composer)

    if compose_receipt is not None and surf == "code":
        compose_receipt["approval_mode"] = approval_mode_chip(fp)


def _code_rail_induction_fallback(exc: BaseException) -> bool:
    from claude_bundles.chat_context_skills import ChatContextSkillsError

    if not isinstance(exc, ChatContextSkillsError):
        return False
    msg = str(exc)
    return "not on the rail" in msg or "still collapsed" in msg or "no toggle" in msg


async def send_prompt(
    page: Page,
    text: str,
    *,
    stargate_execution_id: str = "",
    satellite_execution_id: str = "",
    await_induction_reply: bool = False,
    on_harvest: Callable[[dict], Awaitable[None]] | None = None,
    claude_surface: str | None = None,
    compose_receipt: dict | None = None,
) -> dict | None:
    """Clear the composer, attach leading slash skills, then click submit.

    Contract: leading ``/<slug>\\n`` tokens name Customize skills to attach via
    ``+`` → Skills → pick-each (not typed); remaining body (incl. hybrid escape
    Use-the lines / ``<skills_inline>``) pastes via insert_text. Fail-closed
    submit: composer-local Send click when visible; warm/stream surfaces fall
    back to Enter then Control/Meta+Enter with draft-clear proof.

    Correlation ids optional: threaded into channel-attest telemetry only;
    empty strings are valid for non-seating harness callers.

    When the staged prompt carries ``<!--cdp-required-skills:…-->`` and the
    induction list is non-empty, submits one message: the Use-lines, a blank
    line, then the peeled body (a:37716). The Context grid wait, channel
    attest, and post-submit skills receipt run on that message. A still-closed
    header aborts on the first read. An open grid that stays empty aborts
    after that single submit (the message is already in the thread).

    A prompt with no marker keeps the prior split: a Use-line turn, then the
    body, so attach count and submit count stay as they were.

    After a successful submit, records a non-gating Context → Skills receipt
    (``cdp.skill.context_loaded``) — chips gate submit; the rail is the
    receipt.

    ``await_induction_reply`` waits out a split skill-load turn and returns
    its harvest so reply-wait callers do not seal that ack as the ask
    (a:37267). On the combined message it returns None: the reply to that
    message is the work reply. Paste-half leaves it false.
    """
    from claude_bundles.chat_context_skills import (
        ChatContextSkillsError,
        SkillInductionSnapshot,
        snapshot_skill_induction_before_submit,
    )
    from claude_bundles.composer_session_skills import require_compose_surface
    from claude_bundles.cowork_skill_delivery import (
        SkillDeliveryError,
        attest_delivery_channels,
        await_committed_skill_seals,
        check_delivery_channels_before_submit,
        combine_induction_with_body,
        extract_cdp_required_authority,
        parse_cdp_sealed_skill_channels,
        partition_cdp_skills,
        render_code_surface_inline_block,
        render_skill_induction,
    )
    from claude_bundles.skill_context_receipt import (
        record_post_submit_skills_receipt,
    )
    from claude_bundles.skill_induction_panel import wait_for_induction_panel

    require_compose_surface(page)
    composer = await find_composer(page)
    if composer is None:
        raise RuntimeError(f"composer not found on page url={page.url!r}")
    from claude_bundles.composer_submit import clear_composer_verified

    required_authority = extract_cdp_required_authority(text)
    attach_slugs, inline_slugs, _rest = parse_cdp_sealed_skill_channels(text)
    if required_authority is not None:
        required_for_induction = required_authority
    else:
        required_for_induction = attach_slugs + inline_slugs
    induction_slugs, _inline_only = (
        partition_cdp_skills(required_for_induction)
        if required_for_induction
        else ([], [])
    )

    await clear_composer_verified(page, composer)
    await page.wait_for_timeout(180)

    async def _induction_observed_after_submit(
        induction_slugs: list[str],
        attached_out: list[str],
        *,
        snapshot: SkillInductionSnapshot | None = None,
    ) -> list[str]:
        try:
            wait_kw: dict[str, Any] = {"on_harvest": on_harvest}
            if snapshot is not None:
                wait_kw["snapshot"] = snapshot
            panel = await wait_for_induction_panel(page, induction_slugs, **wait_kw)
            return list(panel.skills)
        except ChatContextSkillsError as exc:
            from claude_bundles.context_rail_absence import (
                recover_induction_slugs_on_rail_error,
            )

            recovered = recover_induction_slugs_on_rail_error(
                exc,
                claude_surface=claude_surface,
                attached=attached_out,
                induction_slugs=induction_slugs,
            )
            if recovered is None:
                raise
            return recovered
        except RuntimeError as exc:
            raise SkillDeliveryError(str(exc)) from exc

    induction_observed: list[str] = []
    reply_baseline: dict | None = None
    marked = required_authority is not None
    if induction_slugs and marked:
        # One submitted message so the first turn has Use-lines and the work
        # body. Panel wait runs after submit (a:37716); panel failures and
        # unrecoverable Context-rail errors are debug-logged in send_prompt (a:27142)
        # and the normal harvest/archive path still runs.
        # claude_surface=code inlines shared_sync via <skills_inline> (a:41730).
        surf_norm = (claude_surface or "").strip().lower()
        skill_seals: list[tuple[str, str]] = []
        induction_set = set(induction_slugs)
        intent = [s for s in inline_slugs if s not in induction_set]
        if surf_norm == "code":
            body_digest = hashlib.sha256(_rest.encode()).hexdigest()
            inline_block, _code_inline_slugs, skill_seals = (
                render_code_surface_inline_block(
                    induction_slugs,
                    satellite_execution_id=str(satellite_execution_id or ""),
                    stargate_execution_id=str(stargate_execution_id or ""),
                    body_digest=body_digest,
                )
            )
            seal_slugs = {slug for slug, _ in skill_seals}
            if seal_slugs != induction_set:
                raise SkillDeliveryError(
                    "code surface inline seals do not cover induction slugs "
                    f"(seals={sorted(seal_slugs)}, induction={sorted(induction_set)}) "
                    "— fail closed (friction a:41730)"
                )
            leading = inline_block
            draft = combine_induction_with_body(inline_block, _rest)
            attest_inlined = intent
            attest_induction: list[str] = []
            attest_surface = "code"
            inline_observed_pre: list[str] | None = None
        else:
            induction_text = render_skill_induction(induction_slugs)
            leading = induction_text
            draft = combine_induction_with_body(induction_text, _rest)
            attest_inlined = inline_slugs
            attest_induction = induction_slugs
            attest_surface = None
            inline_observed_pre = None
        attached_out: list[str] = []
        missing, attach_notes = await _insert_prompt_text(
            page,
            text,
            composer=composer,
            stargate_execution_id=stargate_execution_id,
            satellite_execution_id=satellite_execution_id,
            leading_induction=leading,
            defer_attest=True,
            attached_out=attached_out,
        )
        check_delivery_channels_before_submit(
            required_for_induction,
            attached=attached_out,
            inlined=attest_inlined,
            induction=attest_induction,
            claude_surface=attest_surface,
            inline_observed=inline_observed_pre,
        )
        await page.wait_for_timeout(600)
        pre_submit_snapshot = (
            await snapshot_skill_induction_before_submit(page)
            if surf_norm != "code"
            else None
        )
        await _submit_composer_draft(
            page,
            composer=composer,
            draft_text=draft,
            claude_surface=claude_surface,
            compose_receipt=compose_receipt,
        )
        try:
            if surf_norm == "code":
                induction_observed = []
                observed_inline = await await_committed_skill_seals(page, skill_seals)
                attest_inlined = intent + observed_inline
                inline_observed_post = observed_inline
            else:
                inline_observed_post = None
                induction_observed = await _induction_observed_after_submit(
                    induction_slugs,
                    attached_out,
                    snapshot=pre_submit_snapshot,
                )
            attest_delivery_channels(
                required_for_induction,
                attached=attached_out,
                inlined=attest_inlined,
                induction=induction_observed,
                claude_surface=attest_surface,
                inline_observed=inline_observed_post if surf_norm == "code" else None,
                execution_id=str(stargate_execution_id or ""),
                satellite_execution_id=str(satellite_execution_id or ""),
            )
        except (SkillDeliveryError, ChatContextSkillsError) as exc:
            logger.debug(
                "post-submit skill delivery miss (a:27142): %s",
                exc,
            )
    else:
        if induction_slugs:
            # Unmarked prompts keep the split turn (attach path unchanged).
            pre_induction = (
                await harvest_assistant(page, min_msg_chars=10)
                if await_induction_reply
                else None
            )
            induction_text = render_skill_induction(induction_slugs)
            await composer.click(force=True)
            await page.wait_for_timeout(200)
            await page.keyboard.insert_text(induction_text)
            await page.wait_for_timeout(600)
            pre_submit_snapshot = await snapshot_skill_induction_before_submit(page)
            await _submit_composer_draft(
                page,
                composer=composer,
                draft_text=induction_text,
                claude_surface=claude_surface,
                compose_receipt=compose_receipt,
            )
            induction_observed = await _induction_observed_after_submit(
                induction_slugs,
                [],
                snapshot=pre_submit_snapshot,
            )
            if await_induction_reply:
                from claude_bundles.induction_reply_baseline import (
                    capture_induction_reply_baseline,
                )

                reply_baseline = await capture_induction_reply_baseline(
                    page, before=pre_induction or {}
                )
            await clear_composer_verified(page, composer)
            await page.wait_for_timeout(180)

        typed_payload: list[str] = []
        missing, attach_notes = await _insert_prompt_text(
            page,
            text,
            composer=composer,
            stargate_execution_id=stargate_execution_id,
            satellite_execution_id=satellite_execution_id,
            induction_observed=induction_observed,
            typed_out=typed_payload,
        )
        await page.wait_for_timeout(600)
        # Submit needle must match keyboard.insert_text payload (a:42138).
        draft_text = typed_payload[-1] if typed_payload else text
        await _submit_composer_draft(
            page,
            composer=composer,
            draft_text=draft_text,
            claude_surface=claude_surface,
            compose_receipt=compose_receipt,
        )

    required_authority = extract_cdp_required_authority(text)
    attach_slugs, inline_slugs, _rest = parse_cdp_sealed_skill_channels(text)
    if required_authority is not None:
        required = required_authority
    else:
        required = attach_slugs + inline_slugs
    await record_post_submit_skills_receipt(
        page,
        required=required,
        execution_id=str(stargate_execution_id or ""),
        satellite_execution_id=str(satellite_execution_id or ""),
        claude_surface=claude_surface,
        compose_receipt=compose_receipt,
    )
    del missing, attach_notes
    return reply_baseline


def _is_code_compose_surface(
    *,
    claude_surface: str | None,
    compose_url: str | None,
) -> bool:
    if (claude_surface or "").strip().lower() == "code":
        return True
    url = (compose_url or "").lower()
    return "/claude.ai/code" in url or url.rstrip("/").endswith("/code")


def _is_claude_ai_code_page_url(page_url: str) -> bool:
    """True when the browser is on claude.ai /code compose (not /codex or /code-foo)."""
    host = _claude_ai_host(page_url or "")
    if host not in ("claude.ai", "www.claude.ai"):
        return False
    path = urlparse(page_url or "").path or ""
    return path == "/code" or path.startswith("/code/")


# friction:41151 -- /code now renders a hidden 'More options for Model picker
# chip ...' button that also matches aria-label*="Model" and sorts first, so
# .first.click() timed out. Require a visible button and exclude that decoy.
_CODE_SURFACE_MODEL_BUTTON_SEL = (
    'button[aria-label*="Model"]'
    ':not([aria-label*="More options"]):not([aria-hidden="true"]):visible'
)


# Live /code (2026-12-06): one combined family+effort control, exactly one
# visible, aria-label like "Model: Fable 5.2 High". The aria-label selector
# above is the fallback when the test id is absent.
_CODE_SURFACE_MODEL_TESTID_SEL = '[data-testid="environment-row-model"]:visible'


async def _code_surface_model_button_sel(page: Page) -> str:
    """Selector for the /code model control: the test id, else the aria-label one."""
    try:
        if await locator_count(
            page.locator(_CODE_SURFACE_MODEL_TESTID_SEL), what="model_testid_count"
        ):
            return _CODE_SURFACE_MODEL_TESTID_SEL
    except Exception:
        pass
    return _CODE_SURFACE_MODEL_BUTTON_SEL


_CODE_SURFACE_EFFORT_ALIASES = {
    "low": "Low",
    "medium": "Medium",
    "med": "Medium",
    "high": "High",
    "extra": "Extra",
    "extra high": "Extra",
    "extra-high": "Extra",
    "extra_high": "Extra",
    "extrahigh": "Extra",
    "xhigh": "Extra",
    "max": "Max",
    "maximum": "Max",
}
# The /code Effort submenu rungs, spelled as the page shows them.
CODE_SURFACE_EFFORT_RUNGS = ("Low", "Medium", "High", "Extra", "Max")


def _code_surface_effort_rung(effort: str | None) -> str | None:
    """Map a requested effort onto one /code rung (``Extra``, not ``Extra high``)."""
    key = re.sub(r"\s+", " ", (effort or "").strip().lower())
    return _CODE_SURFACE_EFFORT_ALIASES.get(key)


_CODE_SURFACE_LABEL_RE = re.compile(
    r"^\s*Model:\s*(?P<family>.+?)\s+"
    r"(?P<effort>Low|Medium|High|Extra(?:[\s-]+High)?|Max)\s*$",
    re.IGNORECASE,
)


def _parse_code_surface_model_label(label: str | None) -> dict[str, str] | None:
    """Parse ``Model: {family} {effort}`` from the /code control's aria-label."""
    m = _CODE_SURFACE_LABEL_RE.match(label or "")
    if not m:
        return None
    raw = m.group("effort")
    return {
        "family": m.group("family").strip(),
        "effort": _code_surface_effort_rung(raw) or raw.strip(),
    }


async def _read_code_surface_model_label(page: Page) -> str:
    """Read the model the /code UI exposes (no chat picker dropdown on this surface)."""
    btn = page.locator(await _code_surface_model_button_sel(page))
    if await btn.count():
        label = (
            await btn.first.get_attribute("aria-label") or await btn.first.inner_text()
        ).strip()
        if label:
            return label
    return (await current_model_label(page)).strip()


async def _code_surface_chip(page: Page) -> str:
    """Bounded /code chip read for picker steps; an unreadable chip reads as empty."""
    try:
        label = await bounded(_read_code_surface_model_label(page), what="chip_label")
    except Exception:
        return ""
    return str(label or "").strip()


_CODE_SURFACE_MENU_LIST_RADIOS_JS = """() => {
  const menu = document.querySelector('[role="menu"]');
  if (!menu) return [];
  function ownLabel(el) {
    const aria = (el.getAttribute('aria-label') || '').trim();
    if (aria) return aria;
    const clone = el.cloneNode(true);
    clone.querySelectorAll('[role="menuitemradio"]').forEach((n) => n.remove());
    const raw = (clone.innerText || clone.textContent || '').trim();
    return raw.split(/\\n/).map((s) => s.trim()).filter(Boolean)[0] || '';
  }
  return [...menu.querySelectorAll('[role="menuitemradio"]')].map((el) => ({
    own: ownLabel(el),
    full: ((el.getAttribute('aria-label') || el.textContent || '')).trim(),
  }));
}"""


async def _code_surface_menu_radio_rows(page: Page) -> list[dict[str, str]]:
    """``menuitemradio`` rows scoped to the open /code ``role=menu`` flyout."""
    raw = await bounded(
        page.evaluate(_CODE_SURFACE_MENU_LIST_RADIOS_JS), what="code_menu_rows"
    )
    rows: list[dict[str, str]] = []
    for item in raw or []:
        if not isinstance(item, dict):
            continue
        rows.append(
            {
                "own": str(item.get("own") or "").strip(),
                "full": str(item.get("full") or "").strip(),
            }
        )
    return rows


async def _code_surface_failure_evidence(
    page: Page,
    body: dict,
    poll: PollResult | None,
) -> dict:
    chip, chip_err = await safe_field(
        "chip_label", _read_code_surface_model_label(page)
    )
    trigger = await locator_trigger_evidence(
        page, await _code_surface_model_button_sel(page)
    )
    evidence = await build_step_failure_evidence(
        page,
        chip_label=chip if isinstance(chip, str) else "",
        chip_label_error=chip_err,
        trigger_evidence=trigger,
    )
    if poll is not None:
        return merge_poll_failure(body, poll, evidence)
    merged = dict(body)
    merged.update(evidence)
    merged.setdefault("elapsed_ms", 0)
    merged.setdefault("attempts", 0)
    step = body.get("step")
    if step is not None:
        merged["step"] = step
    return merged


async def _close_menus_into(page: Page, close_out: dict | None) -> None:
    """Close menus; record ``menu_closed`` / ``menu_close_error`` in *close_out*.

    Same keys and shape as ``close_menus_on_failure``.
    """
    close = await close_menus_step(page)
    if close_out is None:
        return
    close_out["menu_closed"] = close.ok
    if not close.ok:
        close_out["menu_close_error"] = close.last_error or "menu_close_failed"


# Click the effort rung by its visible text in the submenu (the last
# ``role=menu``; the model menu is the first). Rows carry no aria-label.
_CODE_SURFACE_CLICK_EFFORT_JS = """(rung) => {
  const menus = [...document.querySelectorAll('[role="menu"]')];
  if (menus.length < 2) return { clicked: false, options: [] };
  const sub = menus[menus.length - 1];
  const want = String(rung || '').trim().toLowerCase();
  const options = [];
  for (const el of sub.querySelectorAll('[role="menuitemradio"]')) {
    const raw = (el.innerText || el.textContent || '').trim();
    const text = (raw.split(/\\n/).map((s) => s.trim()).filter(Boolean)[0] || '');
    options.push(text);
    if (text.toLowerCase() === want) {
      el.click();
      return { clicked: true, options };
    }
  }
  return { clicked: false, options };
}"""


async def _safe_locator_hover(
    locator, *, timeout: int = PICKER_CLICK_TIMEOUT_MS
) -> None:
    """Hover the first match under a native timeout and an outer guard."""
    if not await locator_count(locator, what="hover_target_count"):
        raise RuntimeError("picker_hover_locator_missing")
    await bounded(
        locator.first.hover(force=True, timeout=timeout),
        timeout_ms=timeout + 100,
        what="hover",
    )


async def _hover_open_submenu(
    page: Page,
    *,
    hover: Callable[[], Awaitable[None]],
    ready: Callable[[], Awaitable[bool]],
    deadline_ms: int = PICKER_STEP_DEADLINE_MS,
    max_hovers: int = 3,
) -> PollResult:
    """Hover, then poll ``ready`` for a reveal window; re-hover at most ``max_hovers``.

    Live /code opens the Effort submenu about 400 ms after hover; a click on
    the row does not open it. ``act_clicks`` counts hovers sent.
    """
    t0 = time.monotonic()
    attempts = 0
    hovers = 0
    last_error: str | None = None

    def _elapsed() -> int:
        return int((time.monotonic() - t0) * 1000)

    while True:
        try:
            await hover()
            hovers += 1
        except Exception as exc:
            last_error = str(exc) or type(exc).__name__
        remaining = max(deadline_ms - _elapsed(), 0)
        poll = await poll_step(
            page,
            ready=ready,
            act=None,
            max_acts=0,
            deadline_ms=min(2 * PICKER_HOVER_REVEAL_MS, remaining),
            interval_ms=PICKER_POLL_INTERVAL_MS,
        )
        attempts += poll.attempts
        if poll.last_error:
            last_error = poll.last_error
        if poll.ok:
            return PollResult(True, _elapsed(), attempts, hovers, last_error)
        if _elapsed() >= deadline_ms or hovers >= max_hovers:
            return PollResult(
                False, _elapsed(), attempts, hovers, last_error or "submenu_not_open"
            )


async def _code_surface_set_effort_from_menu(
    page: Page, effort: str, *, close_out: dict | None = None
) -> tuple[bool, PollResult | None]:
    """Set effort through the /code model menu's ``Effort`` row.

    Opens the model menu, HOVERS ``Effort`` (a click does not open it), polls
    for a second ``role=menu``, clicks the rung whose visible text matches
    (Low, Medium, High, Extra, Max), reads the control label back (reported,
    not gated), then closes with Escape until no menu remains. ``False`` with
    the failing step's poll when the menu, the row, the submenu or the rung
    never arrives. When *close_out* is given, the final menu close records
    ``menu_closed`` (and ``menu_close_error``) in it, and the readback lands
    in ``effort_readback``.
    """
    token = _code_surface_effort_rung(effort)
    if not token:
        return False, None
    opened, open_poll = await _open_code_surface_model_menu(page)
    if not opened:
        # A half-mounted menu may remain (B3).
        await _close_menus_into(page, close_out)
        return False, open_poll

    item = page.get_by_role("menuitem", name="Effort", exact=False)

    async def _effort_row_ready() -> bool:
        return bool(await locator_count(item, what="effort_row_count"))

    row_poll = await poll_step(
        page,
        ready=_effort_row_ready,
        act=None,
        max_acts=0,
    )
    if not row_poll.ok:
        await _close_menus_into(page, close_out)
        return False, row_poll

    menus = page.locator('[role="menu"]')

    async def _submenu_ready() -> bool:
        return await locator_count(menus, what="menu_count") >= 2

    async def _hover_effort() -> None:
        await _safe_locator_hover(item)

    submenu_poll = await _hover_open_submenu(
        page, hover=_hover_effort, ready=_submenu_ready
    )
    if not submenu_poll.ok:
        await _close_menus_into(page, close_out)
        return False, submenu_poll
    try:
        picked = await bounded(
            page.evaluate(_CODE_SURFACE_CLICK_EFFORT_JS, token),
            timeout_ms=PICKER_CLICK_TIMEOUT_MS,
            what="effort_radio_click",
        )
    except Exception as exc:
        picked = {"clicked": False, "error": str(exc) or type(exc).__name__}
    if not (isinstance(picked, dict) and picked.get("clicked") is True):
        options = picked.get("options") if isinstance(picked, dict) else None
        error = (picked.get("error") if isinstance(picked, dict) else None) or (
            f"effort_rung_missing:{token}:options={options!r}"
        )
        await _close_menus_into(page, close_out)
        return False, PollResult(
            False,
            submenu_poll.elapsed_ms,
            submenu_poll.attempts,
            submenu_poll.act_clicks,
            error,
        )
    wanted = token.lower()
    settle = await poll_label(
        page,
        read=lambda: _read_code_surface_model_label(page),
        accept=lambda label: _effort_token_from_code_toolbar(label) == wanted,
    )
    await _close_menus_into(page, close_out)
    if close_out is not None:
        close_out["effort_readback"] = _parse_code_surface_model_label(settle.label)
    return True, settle.poll


async def _open_code_surface_model_menu(page: Page) -> tuple[bool, PollResult]:
    """Open the /code model menu; ready when a ``role=menu`` is attached.

    Live /code opens ONE menu (four text-only model radios, an ``Effort`` row,
    ``More models``, a fast-mode checkbox); no second menu is expected here.
    """
    btn = page.locator(await _code_surface_model_button_sel(page))
    try:
        present = bool(await locator_count(btn, what="model_button_count"))
    except Exception as exc:
        return False, PollResult(False, 0, 0, 0, str(exc) or type(exc).__name__)
    if not present:
        return False, PollResult(False, 0, 0, 0, None)

    menu = page.locator('[role="menu"]')

    async def _menu_ready() -> bool:
        return bool(await locator_count(menu, what="menu_count"))

    async def _content_present() -> bool:
        return await menu_content_count(page) > 0

    async def _button_state() -> bool | None:
        return await trigger_open_state(btn)

    async def _click_model() -> None:
        await safe_locator_click(btn)

    async def _recovery() -> None:
        await page.keyboard.press("Escape")

    poll = await open_toggle_step(
        page,
        is_ready=_menu_ready,
        trigger_state=_button_state,
        content_present=_content_present,
        click=_click_model,
        recovery_before_reclick=_recovery,
    )
    return poll.ok, poll


async def _apply_code_surface_model_picker(
    page: Page, requested: str
) -> dict[str, Any]:
    """Open the /code model menu and pick a ``menuitemradio`` for *requested*."""
    verify_req, parsed_effort, menu_family = _code_surface_normalize_request(
        requested or ""
    )
    menu_effort = (
        parsed_effort
        if parsed_effort is not None
        else sealed_ask_default_effort(menu_family)
    )

    def _label_ok(label: str) -> bool:
        check = _code_surface_check_effort(
            menu_family=menu_family, parsed_effort=parsed_effort, label=label
        )
        return label_satisfies_request(verify_req, label, effort=check)

    def _read_label():
        return _read_code_surface_model_label(page)

    before = await _code_surface_chip(page)
    if before and _label_ok(before):
        return {
            "ok": True,
            "step": "code_surface_already_selected",
            "requested": verify_req,
            "current_model": before,
        }
    opened, open_poll = await _open_code_surface_model_menu(page)
    if not opened:
        # A half-mounted menu may remain (B3).
        return await _code_surface_failure_evidence(
            page,
            await close_menus_on_failure(
                page,
                {
                    "ok": False,
                    "step": "code_surface_model_button_missing",
                    "requested": verify_req,
                    "before": before,
                },
            ),
            open_poll,
        )

    rows: list[dict[str, str]] = []

    async def _rows_ready() -> bool:
        nonlocal rows
        rows = await _code_surface_menu_radio_rows(page)
        return bool(rows)

    rows_poll = await poll_step(
        page,
        ready=_rows_ready,
        act=None,
        max_acts=0,
        deadline_ms=PICKER_STEP_DEADLINE_MS,
        interval_ms=PICKER_POLL_INTERVAL_MS,
    )
    available = [
        radio_own_name(str(row.get("own") or ""))
        for row in rows
        if radio_own_name(str(row.get("own") or ""))
    ]
    matched = match_model_request(menu_family, available)
    if not matched:
        fail_poll = rows_poll if not rows_poll.ok else open_poll
        return await _code_surface_failure_evidence(
            page,
            await close_menus_on_failure(
                page,
                {
                    "ok": False,
                    "step": "code_surface_model_not_in_menu",
                    "requested": menu_family,
                    "available_models": available,
                },
            ),
            fail_poll,
        )

    def _pick_radio(menu_rows: list[dict[str, str]]) -> int | None:
        index = index_for_named_radio(menu_rows, matched)
        if index is None:
            index = prefer_model_name_index(menu_family, menu_rows)
        return index

    async def _reread_rows() -> list[dict[str, str]]:
        return await _code_surface_menu_radio_rows(page)

    # Clicked by identity at click time; a re-render re-reads, never a stale index.
    clicked_row, click_poll = await click_radio_by_identity(
        page,
        read_rows=_reread_rows,
        pick=_pick_radio,
        scoped=True,
        initial_rows=rows,
    )
    if clicked_row is None:
        body: dict[str, Any] = {
            "ok": False,
            "step": "code_surface_model_radio_missing",
            "requested": verify_req,
            "matched": matched,
        }
        if click_poll.last_error:
            body["click_error"] = click_poll.last_error
        body = await close_menus_on_failure(page, body)
        return await _code_surface_failure_evidence(page, body, rows_poll)

    # End state of the radio click: the toolbar names the family. Effort is
    # the next step, so it is not part of this poll.
    picked = await poll_label(
        page,
        read=_read_label,
        accept=lambda label: family_attested(verify_req, label),
    )
    if not picked.ok:
        return await _code_surface_failure_evidence(
            page,
            await close_menus_on_failure(
                page,
                {
                    "ok": False,
                    "step": "code_surface_model_pick_unverified",
                    "requested": verify_req,
                    "before": before,
                    "after": picked.label,
                },
            ),
            picked.poll,
        )
    await close_menus_step(page)
    if menu_effort:
        effort_close: dict[str, Any] = {}
        effort_ok, effort_poll = await _code_surface_set_effort_from_menu(
            page, menu_effort, close_out=effort_close
        )
        if not effort_ok:
            effort_body: dict[str, Any] = {
                "ok": False,
                "step": "code_surface_effort_menu_failed",
                "requested": verify_req,
                "effort": menu_effort,
            }
            if "menu_closed" in effort_close:
                effort_body.update(effort_close)
            else:
                effort_body = await close_menus_on_failure(page, effort_body)
            return await _code_surface_failure_evidence(page, effort_body, effort_poll)
    # Menus are closed. Read the control's aria-label back and report the
    # parsed ``Model: {family} {effort}``. An unreadable (empty or ``unknown``)
    # readback fails closed here, since the pre-send assert defers on it; a
    # readable mismatch is reported and fails at
    # ``_assert_code_surface_model_before_send``.
    verdict = await poll_label(page, read=_read_label, accept=_label_ok)
    readback_label = verdict.label or await _code_surface_chip(page)
    if not verdict.ok and _code_surface_label_unreadable(readback_label):
        return await _code_surface_failure_evidence(
            page,
            await close_menus_on_failure(
                page,
                {
                    "ok": False,
                    "step": "code_surface_model_pick_unverified",
                    "requested": verify_req,
                    "before": before,
                    "after": readback_label,
                },
            ),
            verdict.poll,
        )
    return {
        "ok": True,
        "step": "code_surface_model_picked",
        "requested": verify_req,
        "current_model": readback_label,
        "matched": matched,
        "readback": _parse_code_surface_model_label(readback_label),
        "readback_ok": verdict.ok,
    }


def _model_info_from_compose_v2_chip(model: str) -> dict | None:
    """Return picker info when bare ``/new`` compose v2 already set the model chip."""
    from claude_bundles.compose_setup_emit import last_bare_compose_ensure

    compose = last_bare_compose_ensure() or {}
    chip = compose.get("model_chip")
    if not isinstance(chip, dict) or not chip.get("ok"):
        return None
    after = chip.get("after") if isinstance(chip.get("after"), dict) else {}
    return {
        "ok": True,
        "step": "compose_v2_model_chip",
        "requested": model,
        "current_model": after.get("model_label"),
        "model_chip": chip,
    }


async def _pick_compose_model(
    page: Page,
    model: str,
    *,
    project_uuid: str | None,
    ensure_cowork_auto: bool,
) -> dict:
    """Select model when compose v2 chip ensure did not already attest."""
    if not project_uuid and ensure_cowork_auto:
        via_chip = _model_info_from_compose_v2_chip(model)
        if via_chip is not None:
            return via_chip
        if await picker_attests_request(page, model):
            return {
                "ok": True,
                "step": "compose_v2_model_attested",
                "requested": model,
            }
    return await select_model(page, model)


async def _compose_model_selected(
    page: Page,
    model: str,
    *,
    compose_url: str | None = None,
    project_uuid: str | None = None,
    ensure_cowork_auto: bool = True,
    claude_surface: str | None = None,
    stargate_execution_id: str = "",
    satellite_execution_id: str = "",
) -> dict:
    """Land compose, select picker model, recover from chrome detours / warm CSE."""
    compose_kw = {
        "stargate_execution_id": stargate_execution_id,
        "satellite_execution_id": satellite_execution_id,
    }
    if project_uuid:
        await goto_fresh_compose(page, project_uuid=project_uuid, **compose_kw)
    else:
        url = compose_url or "https://claude.ai/new"
        await goto_fresh_compose(
            page,
            compose_url=url,
            ensure_cowork_auto=ensure_cowork_auto,
            model_request=model if ensure_cowork_auto else None,
            **compose_kw,
        )
    composer = await find_composer(page)
    if composer is not None:
        await composer.click(force=True)
        await page.wait_for_timeout(800)
    if _is_code_compose_surface(claude_surface=claude_surface, compose_url=compose_url):
        page_url = page.url or ""
        if not _is_claude_ai_code_page_url(page_url):
            return {
                "ok": False,
                "error": "code_surface_not_on_code_page",
                "url": page_url,
            }
        pick = await _apply_code_surface_model_picker(page, model)
        if not pick.get("ok"):
            return pick
        # The picker's polled verdict label; else one polled, bounded read.
        model_ran = str(pick.get("current_model") or "").strip()
        if not model_ran:
            ran = await poll_label(
                page, read=lambda: _read_code_surface_model_label(page), accept=bool
            )
            model_ran = ran.label or "unknown"
        return {
            "ok": True,
            "step": "code_surface_page_model",
            "requested": model,
            "model_ran": model_ran,
            "current_model": model_ran,
            "code_surface_pick": pick.get("step"),
        }
    model_info = await _pick_compose_model(
        page,
        model,
        project_uuid=project_uuid,
        ensure_cowork_auto=ensure_cowork_auto,
    )
    if not model_info.get("ok"):
        return model_info
    # Model picker clicks can land on settings / scheduled-task — re-land + re-pick.
    if (
        "/new" not in (page.url or "")
        and "/cowork/" not in (page.url or "")
        and "/code" not in (page.url or "")
    ):
        if project_uuid:
            await goto_fresh_compose(page, project_uuid=project_uuid, **compose_kw)
        else:
            await goto_fresh_compose(
                page,
                compose_url=compose_url or "https://claude.ai/new",
                ensure_cowork_auto=ensure_cowork_auto,
                model_request=model if ensure_cowork_auto else None,
                **compose_kw,
            )
        model_info = await _pick_compose_model(
            page,
            model,
            project_uuid=project_uuid,
            ensure_cowork_auto=ensure_cowork_auto,
        )
        if not model_info.get("ok"):
            return model_info
    # Warm CSE/chat retains the prior family — fresh dispatch must use /new.
    if in_active_chat(page.url or "") and not await picker_attests_request(page, model):
        if project_uuid:
            await goto_fresh_compose(page, project_uuid=project_uuid, **compose_kw)
        else:
            await goto_fresh_compose(
                page,
                compose_url=compose_url or "https://claude.ai/new",
                ensure_cowork_auto=ensure_cowork_auto,
                model_request=model if ensure_cowork_auto else None,
                **compose_kw,
            )
        model_info = await _pick_compose_model(
            page,
            model,
            project_uuid=project_uuid,
            ensure_cowork_auto=ensure_cowork_auto,
        )
    return model_info


async def project_ask_on_page(
    page: Page,
    prompt: str,
    *,
    project_uuid: str,
    model: str = "opus-5",
    delete_after: bool = True,
    timeout_s: int = 360,
    min_growth: int = 50,
    min_body: int = 40,
    archive_path: str | None = None,
    execution_id: str | None = None,
    stargate_execution_id: str = "",
    on_harvest: Callable[[dict], Awaitable[None]] | None = None,
    expected_size: ExpectedSize = "auto",
    harvest_source: HarvestSource = "auto",
    download_output: bool = False,
    purpose: str = "ask",
    claude_surface: str | None = None,
) -> ProjectAskResult:
    """Run one sealed ask on an existing Playwright page.

    ``execution_id`` remains the **satellite** admit id (archive path only).
    ``stargate_execution_id`` is the Stargate seating id threaded into skill
    delivery attest (payload key ``execution_id``).
    ``claude_surface`` when ``"code"`` threads into ``send_prompt`` so marked
    prompts use inline skill seals instead of the induction panel path.
    ``job=delivery-review`` keeps harvest open until a parseable VERDICT lands
    (a:37156 skill-induction seal).
    """
    dest = project_url(project_uuid)
    anchor: ReplyAnchor | None = None
    model_info: dict = {}
    try:
        model_info = await _compose_model_selected(
            page,
            model,
            project_uuid=project_uuid,
            stargate_execution_id=stargate_execution_id,
            satellite_execution_id=str(execution_id or ""),
            claude_surface=claude_surface,
        )
        if not model_info.get("ok"):
            return ProjectAskResult(
                ok=False,
                body="",
                url=page.url,
                project_uuid=project_uuid,
                project_url=dest,
                model=model_info,
                body_len=0,
                delete_after=None,
                error=f"model select failed: {model_info}",
            )
        if model_info.get("step") == "code_surface_page_model":
            try:
                _assert_code_surface_model_before_send(model, model_info)
            except RuntimeError as exc:
                return ProjectAskResult(
                    ok=False,
                    body="",
                    url=page.url,
                    project_uuid=project_uuid,
                    project_url=dest,
                    model=model_info,
                    body_len=0,
                    delete_after=None,
                    error=str(exc),
                )
        probe = ReplyAnchor(anchor_marker(prompt))
        anchor = probe.after(
            await harvest_assistant(page, min_msg_chars=10, anchor=probe)
        )
        await send_prompt(
            page,
            prompt,
            stargate_execution_id=stargate_execution_id,
            satellite_execution_id=str(execution_id or ""),
            await_induction_reply=True,
            on_harvest=on_harvest,
            claude_surface=claude_surface,
            compose_receipt=model_info,
        )
        state = await wait_assistant_reply(
            page,
            anchor=anchor,
            tail_hold=True,
            timeout_s=timeout_s,
            poll_ms=500,
            min_growth=min_growth,
            min_body=min_body,
            on_harvest=on_harvest,
            require_review_verdict=(purpose or "").strip().lower() == "review",
        )
        body = finalize_scrape_body(state.get("body") or "")
        attested = _attest_model(model, state, model_info)
        cards = artifact_cards_from_state(state)
        harvest_provenance: HarvestProvenance | None = None
        try:
            harvest = await resolve_harvest_body(
                page,
                body,
                harvest_source=harvest_source,
                expected_size=expected_size,
                download_output=download_output,
                cortex_files_root=cortex_files_root_from_env(),
                artifact_cards=cards,
            )
        except OutputDownloadError as exc:
            # Refuse the archive, keep the transcript — see OutputDownloadError.
            unresolved = bool(cards) and "artifact_card_without_body" in str(exc)
            return ProjectAskResult(
                ok=False,
                body=exc.chat_body,
                url=str(state.get("url") or page.url),
                project_uuid=project_uuid,
                project_url=dest,
                model=model_info,
                body_len=len(exc.chat_body),
                delete_after=None,
                error=str(exc),
                attested_model=attested,
                harvest_provenance=None,
                artifact_cards=tuple(cards),
                artifact_cards_unresolved=unresolved,
            )
        archive_body = harvest.content
        harvest_provenance = harvest.provenance
        archive_uri = None
        if archive_path:
            try:
                archive_uri = archive_harvest(
                    body=archive_body,
                    url=str(state.get("url") or page.url),
                    project_uuid=project_uuid,
                    model=model_info,
                    attested_model=attested,
                    archive_path=archive_path,
                    execution_id=execution_id,
                    stargate_execution_id=stargate_execution_id or None,
                    artifact_cards=cards,
                    artifact_cards_unresolved=False,
                    error_banner_text=state.get("error_banner_text"),
                    error_banner_match=state.get("error_banner_match"),
                )
            except HarvestArchiveError as exc:
                return ProjectAskResult(
                    ok=False,
                    body=archive_body,
                    url=str(state.get("url") or page.url),
                    project_uuid=project_uuid,
                    project_url=dest,
                    model=model_info,
                    body_len=len(archive_body),
                    delete_after=None,
                    error=str(exc),
                    attested_model=attested,
                    harvest_provenance=None,
                )
        elif delete_after:
            # Fable MUST: delete only after archive — refuse if no path provided
            return ProjectAskResult(
                ok=False,
                body=archive_body,
                url=str(state.get("url") or page.url),
                project_uuid=project_uuid,
                project_url=dest,
                model=model_info,
                body_len=len(archive_body),
                delete_after=None,
                error="archive_path required before delete (archive-before-delete bind)",
                attested_model=attested,
            )
        delete_result = None
        if delete_after and archive_uri:
            delete_result = await delete_chat_if_active(page, return_to=dest)
        return ProjectAskResult(
            ok=True,
            body=archive_body,
            url=str(state.get("url") or page.url),
            project_uuid=project_uuid,
            project_url=dest,
            model=model_info,
            body_len=len(archive_body),
            delete_after=delete_result,
            archive_uri=archive_uri,
            attested_model=attested,
            harvest_provenance=harvest_provenance,
            artifact_cards=tuple(cards),
            artifact_cards_unresolved=False,
        )
    except HarvestIncompleteError as exc:
        # a:37226 — preserve nonzero last scrape; bare Exception path zeroed body.
        partial = finalize_scrape_body(exc.body or "")
        return ProjectAskResult(
            ok=False,
            body=partial,
            url=page.url or "",
            project_uuid=project_uuid,
            project_url=dest,
            model={},
            body_len=len(partial),
            delete_after=None,
            error=str(exc),
        )
    except Exception as exc:  # noqa: BLE001 — surface to CLI ledger; ¬delete
        return ProjectAskResult(
            ok=False,
            body="",
            url=page.url or "",
            project_uuid=project_uuid,
            project_url=dest,
            model={},
            body_len=0,
            delete_after=None,
            error=str(exc),
        )


async def run_project_ask(
    prompt: str,
    *,
    project_uuid: str,
    model: str = "opus-5",
    delete_after: bool = True,
    cdp_url: str = DEFAULT_CDP_URL,
    timeout_s: int = 360,
    min_growth: int = 50,
    min_body: int = 40,
    archive_path: str | None = None,
    execution_id: str | None = None,
    stargate_execution_id: str = "",
    on_harvest: Callable[[dict], Awaitable[None]] | None = None,
    expected_size: ExpectedSize = "auto",
    harvest_source: HarvestSource = "auto",
    download_output: bool = False,
    purpose: str = "ask",
    target_id: str | None = None,
    claude_surface: str | None = None,
) -> ProjectAskResult:
    """Connect CDP, run one sealed ask, disconnect.

    ``execution_id`` = satellite admit id (archive); ``stargate_execution_id``
    threads into skill-delivery attest correlation keys.
    ``claude_surface`` is forwarded to ``project_ask_on_page`` for /code inline
    skill delivery when callers supply it.
    """
    pw, _browser, ctx, _page0 = await connect_cdp(cdp_url)
    try:
        if target_id:
            from claude_bundles.cdp_registry.tab_rows_reopen import (
                select_page_by_target_id,
            )

            page = await select_page_by_target_id(ctx, target_id)
        else:
            page = await pick_chat_page(ctx, prefer_url_substr="/new")
        return await project_ask_on_page(
            page,
            prompt,
            project_uuid=project_uuid,
            model=model,
            delete_after=delete_after,
            timeout_s=timeout_s,
            min_growth=min_growth,
            min_body=min_body,
            archive_path=archive_path,
            execution_id=execution_id,
            stargate_execution_id=stargate_execution_id,
            on_harvest=on_harvest,
            expected_size=expected_size,
            harvest_source=harvest_source,
            download_output=download_output,
            purpose=purpose,
            claude_surface=claude_surface,
        )
    finally:
        await pw.stop()
