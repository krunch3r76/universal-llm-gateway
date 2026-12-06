"""Resolve prompts and run claude_bundles project-ask on a registry lane."""

from __future__ import annotations

import asyncio
import hashlib
import logging
import os
import re
import subprocess
import sys
import threading
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from claude_bundles import cdp_registry
from claude_bundles.cdp_registry.birth_claim import record_hop_birth_claim
from claude_bundles.cdp_registry.driving_seat import (
    ensure_driving_operator_seat,
    launch_or_defer,
)
from claude_bundles.cdp_registry.houseless_seat_row import (
    houseless_seat_exit_branch,
    is_houseless_tab_registration,
)
from claude_bundles.compose_setup_emit import compose_runner_quota_fields
from claude_bundles.cowork_output_download import should_attempt_output_download
from claude_bundles.cse_url import parse_claude_seat_address
from claude_bundles.cse_wake_retain import registration_has_wake_debt
from claude_bundles.project_ask import (
    HarvestArchiveError,
    ProjectAskResult,
    archive_harvest,
    run_project_ask,
)
from claude_bundles.project_ask_abort import abort_cleanup, deregister_on_exit
from claude_bundles.project_ask_conversation import run_project_conversation
from claude_bundles.project_ask_prompt_files import (
    project_root_base,
    resolve_prompt_path,
)
from claude_bundles.what_is_running_view import OPERATOR_PURPOSES
from cortex_store.files_path_normalize import normalize_cortex_files_path

from cdp_ask.models import SubmitProjectAskRequest, classify_stall_stage
from cdp_ask.overlay_effort_retry import run_with_overlay_retry
from cdp_ask.page_liveness import (
    LadderAdvanceState,
    LadderCallbacks,
    advance_ladder_from_harvest,
    make_harvest_ladder_hook,
)
from cdp_ask.project_select import apply_project_select
from cdp_ask.standing_pins import resolve_cdp_ask_browser_host_row
from cdp_ask.unverifiable import (
    converse_fail_error,
    converse_stall_stage,
    is_host_lost_error,
    is_unverifiable_stall,
)

logger = logging.getLogger(__name__)

_CLAUDE_CODE_COMPOSE_URL = "https://claude.ai/code"


def _compose_args_for_surface(
    req: SubmitProjectAskRequest,
) -> tuple[str | None, bool]:
    """Return (compose_url, ensure_cowork_auto) for no_project_uuid consult."""
    if (req.claude_surface or "cowork").strip().lower() == "code":
        return _CLAUDE_CODE_COMPOSE_URL, False
    return None, req.ensure_cowork_auto


_TMP_FALLBACK_HARVEST_ROOT = Path("/tmp/cdp-ask-files")
_NFS_CORTEX_FILES_ROOT = Path("/mnt/torus/mcp-data/files")


class HarvestRootMismatchError(RuntimeError):
    """CORTEX_FILES_ROOT pinned to /tmp while the NFS cortex files mount is live."""

    def __init__(self, detail: str = "") -> None:
        base = "harvest_root_mismatch"
        super().__init__(f"{base}: {detail}" if detail else base)


def _is_tmp_fallback_harvest_root(root: Path) -> bool:
    return root.resolve() == _TMP_FALLBACK_HARVEST_ROOT.resolve()


def _nfs_cortex_files_accessible() -> bool:
    """Probe NFS mount with wall-clock timeout — never bare ``Path.is_dir``."""
    completed = subprocess.run(
        ["timeout", "2", "test", "-d", str(_NFS_CORTEX_FILES_ROOT)],
        check=False,
        capture_output=True,
        timeout=3,
    )
    return completed.returncode == 0


def _raise_harvest_root_mismatch_if_misconfigured(root: Path) -> None:
    if _is_tmp_fallback_harvest_root(root) and _nfs_cortex_files_accessible():
        raise HarvestRootMismatchError(
            f"CORTEX_FILES_ROOT={root} while {_NFS_CORTEX_FILES_ROOT} is reachable"
        )


def _compose_witness_satellite_id(error: str | None, execution_id: str) -> str | None:
    """Return None when the harness failed before compose (model select, staging)."""
    if "model select failed" in (error or "").lower():
        return None
    return execution_id or None


def _open_tab_lane(
    req: SubmitProjectAskRequest, *, holder: str, host_row: dict | None = None
):
    from claude_bundles.cdp_registry.models import (
        AccountNotSignedInError,
        resolve_account_id,
    )
    from claude_bundles.cdp_registry.tab_rows import open_tab_row_for_ask

    try:
        account_id = resolve_account_id(
            req.account_id,
            purpose=req.purpose,
            holder=holder,
            parent_thread=req.parent_thread,
            model=req.model,
        )
    except AccountNotSignedInError as exc:
        raise RuntimeError(f"cdp_ask account routing refused: {exc}") from exc
    effective_host = host_row
    if effective_host is None and account_id == "default":
        effective_host = resolve_cdp_ask_browser_host_row()
    return open_tab_row_for_ask(
        holder=holder,
        purpose=req.purpose,
        mission_kind=req.mission_kind,
        parent_thread=req.parent_thread,
        host_row=effective_host,
        account_id=account_id,
    )


def _custody_job_for(req: SubmitProjectAskRequest):
    """Return the custody job for this execution's launches, or None.

    The job is the execution's Stargate execution id. A request that carries
    none launches uncustodied, the same as any other jobless service launch.
    """
    from claude_bundles.cdp_registry.custody_write import CustodyJob

    execution_id = resolve_stargate_execution_id(req)
    if not execution_id:
        return None
    return CustodyJob("service_execution", execution_id)


def bind_execution_lane(req: SubmitProjectAskRequest, *, holder: str):
    """Bind the Chrome host for one project-ask execution.

    Operator-proxy (non-hop) executions on a named ``parent_thread`` reuse or
    mint the driving operator seat so census can see the seated window after
    hop Chromes go dormant. Non-operator purposes (and operator fallbacks)
    open a disposable tab row via ``_open_tab_lane`` / ``open_tab_row_for_ask``.
    Hop operator binds mint a fresh ``register_lane`` host row when seat defer
    does not apply. Operator-purpose bind then retires every other registry
    row on that lane so a Cowork hop with no occupy target does not leave
    ``ambiguous_matches``.
    """
    purpose = (req.purpose or "").strip()
    kind = (req.mission_kind or "").strip()
    parent = (req.parent_thread or "").strip()
    pred = (req.predecessor_registration_id or "").strip()
    if kind == "hop" and pred:
        from claude_bundles import cdp_registry_store as store
        from claude_bundles.cdp_registry.models import (
            RegistryError,
            SeatContended,
            normalize_account_id,
        )

        pred_account: str | None = None
        pred_job = _custody_job_for(req)
        pred_peek = store.load_active().get(pred)
        if isinstance(pred_peek, dict):
            pred_account = normalize_account_id(pred_peek.get("account_id"))
        try:
            launch_or_defer(
                "hop_predecessor_relaunch",
                lambda: cdp_registry.relaunch_dormant(
                    pred, holder=holder, job=pred_job
                ),
                account_id=pred_account,
            )
            active = store.load_active()
            row = active.get(pred)
            if isinstance(row, dict):
                active = {
                    **active,
                    pred: {**row, "predecessor_hold_until": time.time() + 1800},
                }
                store.write_active(active)
        except (RegistryError, SeatContended):
            pass
    from claude_bundles.cdp_registry.models import (
        AccountNotSignedInError,
        OperatorSeatDeferred,
        resolve_account_id,
    )

    try:
        account_id = resolve_account_id(
            req.account_id,
            purpose=req.purpose,
            holder=holder,
            parent_thread=req.parent_thread,
            model=req.model,
        )
    except AccountNotSignedInError as exc:
        raise RuntimeError(f"cdp_ask account routing refused: {exc}") from exc
    joined: list = []
    job = _custody_job_for(req)
    if purpose in OPERATOR_PURPOSES and kind != "hop" and parent:
        try:
            seat = ensure_driving_operator_seat(
                holder=holder,
                parent_thread=parent,
                purpose=purpose,
                mission_kind=kind or "root",
                joined=joined,
                account_id=account_id,
                job=job,
            )
        except OperatorSeatDeferred:
            seat = _open_tab_lane(req, holder=holder)
    elif kind == "hop":
        if purpose in OPERATOR_PURPOSES:
            try:
                seat = launch_or_defer(
                    "hop_register_lane_mint",
                    lambda: cdp_registry.register_lane(
                        holder=holder,
                        purpose=req.purpose,
                        mission_kind=req.mission_kind,
                        parent_thread=req.parent_thread,
                        account_id=account_id,
                        job=job,
                    ),
                    account_id=account_id,
                )
            except OperatorSeatDeferred:
                seat = _open_tab_lane(req, holder=holder)
        else:
            seat = _open_tab_lane(req, holder=holder)
    else:
        seat = _open_tab_lane(req, holder=holder)
    reg_id = str(getattr(seat, "registration_id", "") or "").strip()
    if purpose in OPERATOR_PURPOSES and parent and reg_id:
        from claude_bundles import cdp_registry_store as store
        from claude_bundles.cdp_registry.models import STATUS_TAB
        from claude_bundles.cdp_registry.session_address import (
            retire_predecessor_identity,
        )

        row = store.load_active().get(reg_id)
        is_tab = isinstance(row, dict) and row.get("status") == STATUS_TAB
        allocating = isinstance(row, dict) and row.get("status") == "allocating"
        if not is_tab and not joined and not allocating:
            retire_predecessor_identity(reg_id, parent_thread=parent)
    return seat


def _persist_session_address(
    registration_id: str,
    url: str | None,
    *,
    execution_id: str = "",
) -> None:
    """Record CSE chat_url on the registry row as soon as it is observed."""
    raw = (url or "").strip()
    if not raw:
        return
    parsed = parse_claude_seat_address(raw)
    if parsed is None or parsed.kind not in (
        "unified_chat",
        "cowork_cse",
        "code_session",
    ):
        return
    bind_url = parsed.canonical_url
    from claude_bundles.cdp_registry.models import STATUS_TAB

    row = cdp_registry._load_active().get(registration_id)
    if isinstance(row, dict) and row.get("status") == STATUS_TAB:
        from claude_bundles.cdp_registry.tab_rows import set_tab_chat_url

        set_tab_chat_url(
            registration_id,
            chat_url=bind_url,
            execution_id=execution_id or None,
        )
        return
    cdp_registry.bind_session_address(
        registration_id,
        chat_url=bind_url,
        execution_id=execution_id or None,
    )


def _latch_streaming_attachment(
    registration_id: str,
    url: str | None,
    *,
    execution_id: str = "",
    record_claim: Callable[..., str] = record_hop_birth_claim,
) -> None:
    """Record the hop birth claim, then append ``attachment_observed`` and fold."""
    from claude_bundles.cdp_registry.attachment_journal import (
        append_attachment_journal,
        fold_attachment_journal,
        has_attachment_observed,
    )

    raw = (url or "").strip()
    if not raw:
        return
    parsed = parse_claude_seat_address(raw)
    if parsed is None or parsed.kind not in ("unified_chat", "cowork_cse"):
        return
    latch_url = parsed.canonical_url
    if has_attachment_observed(registration_id, latch_url):
        fold_attachment_journal()
        return
    try:
        record_claim(registration_id, chat_url=latch_url, execution_id=execution_id)
    except Exception:  # noqa: BLE001 — the URL is published even when the claim fails
        logger.warning(
            "hop birth claim failed registration_id=%s execution_id=%s",
            registration_id,
            execution_id,
            exc_info=True,
        )
        from claude_bundles import cdp_registry_events

        cdp_registry_events.emit(
            cdp_registry_events.cdp_provenance_unresolved(
                chat_url=latch_url,
                reason="birth_claim_failed",
                correlation_id=execution_id or None,
            )
        )
    append_attachment_journal(
        registration_id=registration_id,
        chat_url=latch_url,
        attach_proof="streaming",
        execution_id=execution_id or None,
    )
    fold_attachment_journal()


def poll_banner_fields_from_harvest(state: dict[str, Any]) -> dict[str, str]:
    """Extract optional poll-plane banner keys from a ``HARVEST_JS`` sample."""
    out: dict[str, str] = {}
    match = (state.get("error_banner_match") or "").strip()
    text = (state.get("error_banner_text") or "").strip()
    if match:
        out["error_banner_match"] = match
    if text:
        out["error_banner_text"] = text
    return out


def _wrap_harvest_with_address(
    on_harvest: Callable[[dict[str, Any]], Awaitable[None]] | None,
    *,
    registration_id: str,
    execution_id: str,
    poll_banner_sink: dict[str, str] | None = None,
    on_poll_harvest: Callable[[dict[str, Any]], Awaitable[None]] | None = None,
) -> Callable[[dict[str, Any]], Awaitable[None]]:
    """Compose harvest hook: latch attachment only when ``streaming`` is true."""

    async def _hook(state: dict[str, Any]) -> None:
        if poll_banner_sink is not None:
            poll_banner_sink.update(poll_banner_fields_from_harvest(state))
        if on_poll_harvest is not None:
            await on_poll_harvest(state)
        if state.get("streaming") is True:
            _latch_streaming_attachment(
                registration_id,
                str(state.get("url") or "") or None,
                execution_id=execution_id,
            )
        if on_harvest is not None:
            await on_harvest(state)

    return _hook


async def _release_f6_and_advance_proof(
    *,
    progress: LadderAdvanceState | None,
    ladder: LadderCallbacks | None,
    archive_uri: str | None,
) -> None:
    """Clear F6 pending after archive land so content_proof can fire (A2).

    ``output_download_pending`` blocks thin pre-download archives during wait.
    Once ``resolve_harvest_body`` + ``archive_harvest`` have stamped the final
    bytes, the flag must clear and the ladder must re-sample — otherwise
    content_proof stays suppressed for the whole download-attempting run.
    """
    if progress is None or ladder is None or not archive_uri:
        return
    if not progress.output_download_pending:
        return
    progress.output_download_pending = False
    await advance_ladder_from_harvest(
        {
            "streaming": False,
            "stop": False,
            "tool_pause": False,
            "body_len": max(progress.min_bytes, 1),
        },
        callbacks=ladder,
        progress=progress,
    )


class ArchivePathError(ValueError):
    """Raised when explicit archive_path cannot resolve under CORTEX_FILES_ROOT."""

    def __init__(self, teaching: dict[str, Any]) -> None:
        self.teaching = teaching
        super().__init__(teaching.get("error") or "archive_path invalid")


def cortex_files_root() -> Path:
    """Return the resolved CORTEX_FILES_ROOT path (env override or default mount)."""
    raw = os.environ.get("CORTEX_FILES_ROOT", "").strip()
    if raw:
        return Path(raw).expanduser().resolve()
    return (Path.home() / "mcp-data" / "files").resolve()


@dataclass(frozen=True)
class HarvestRootHealth:
    harvest_root: str
    harvest_root_ok: bool


_HARVEST_ROOT_HEALTH_CACHE_TTL_S = 30.0
_harvest_root_health_lock = threading.Lock()
_cached_harvest_root_health: HarvestRootHealth | None = None
_cached_harvest_root_health_at: float | None = None


def _harvest_root_dir_accessible(root: Path) -> bool:
    """Probe harvest root with wall-clock timeout — never bare ``Path.is_dir``."""
    completed = subprocess.run(
        ["timeout", "2", "test", "-d", str(root)],
        check=False,
        capture_output=True,
        timeout=3,
    )
    return completed.returncode == 0


def resolve_harvest_root_health() -> HarvestRootHealth:
    """Resolve harvest-root reachability off the /health request path."""
    root = cortex_files_root()
    root_s = str(root)
    if not _harvest_root_dir_accessible(root):
        return HarvestRootHealth(harvest_root=root_s, harvest_root_ok=False)
    try:
        _raise_harvest_root_mismatch_if_misconfigured(root)
    except HarvestRootMismatchError:
        return HarvestRootHealth(harvest_root=root_s, harvest_root_ok=False)
    return HarvestRootHealth(harvest_root=root_s, harvest_root_ok=True)


def peek_harvest_root_health() -> HarvestRootHealth:
    """Return cached harvest-root health for /health; miss or TTL → degraded false."""
    with _harvest_root_health_lock:
        if (
            _cached_harvest_root_health is None
            or _cached_harvest_root_health_at is None
        ):
            return HarvestRootHealth("", False)
        if (
            time.monotonic() - _cached_harvest_root_health_at
            > _HARVEST_ROOT_HEALTH_CACHE_TTL_S
        ):
            return HarvestRootHealth(
                _cached_harvest_root_health.harvest_root,
                False,
            )
        return _cached_harvest_root_health


def note_harvest_root_health(state: HarvestRootHealth) -> None:
    """Record a harvest-root sample for ``peek_harvest_root_health``."""
    global _cached_harvest_root_health, _cached_harvest_root_health_at
    with _harvest_root_health_lock:
        _cached_harvest_root_health = state
        _cached_harvest_root_health_at = time.monotonic()


def refresh_harvest_root_health() -> HarvestRootHealth:
    """Run ``resolve_harvest_root_health`` off the request path and refresh cache."""
    state = resolve_harvest_root_health()
    note_harvest_root_health(state)
    return state


def _reset_harvest_root_health_cache_for_tests() -> None:
    """Clear the in-process harvest-root cache (tests only)."""
    global _cached_harvest_root_health, _cached_harvest_root_health_at
    with _harvest_root_health_lock:
        _cached_harvest_root_health = None
        _cached_harvest_root_health_at = None


def verify_harvest_root() -> Path:
    """Return CORTEX_FILES_ROOT after verifying the harvest directory exists."""
    root = cortex_files_root()
    if not root.is_dir():
        raise RuntimeError(
            "CORTEX_FILES_ROOT harvest root missing or unreachable "
            f"({root}). Set CORTEX_FILES_ROOT to the live cortex files mount "
            "(doc shorthand /mcp-data/files/ is not a Jupiter path)."
        )
    _raise_harvest_root_mismatch_if_misconfigured(root)
    return root


def resolve_archive_path(raw: str) -> str:
    """Resolve explicit archive_path under live CORTEX_FILES_ROOT."""
    root = verify_harvest_root()
    rel, err = normalize_cortex_files_path(
        raw,
        root,
        field="archive_path",
        reason_prefix="archive_path",
    )
    if err is not None:
        raise ArchivePathError(err)
    assert rel is not None
    abs_path = (root / rel).resolve()
    try:
        abs_path.relative_to(root.resolve())
    except ValueError as exc:
        raise ArchivePathError(
            {
                "error": f"archive_path escapes CORTEX_FILES_ROOT: {exc}",
                "reason": "archive_path.sandbox_escape",
                "field": "archive_path",
                "expected": "path resolved under CORTEX_FILES_ROOT",
                "files_root": str(root.resolve()),
                "received": raw,
                "hint": "Do not use .. or absolute paths outside the sandbox.",
            }
        ) from exc
    return str(abs_path)


def resolve_followup_prompt(req: object) -> str:
    """Load one prompt string for followup (inline, cortex URI, or path).

    Prefer ``prompt_uri`` for large advisories. Raises ``ValueError`` when all
    ingress fields are absent (caller maps to ``no_prompt``).

    a:37183 A2 — conductor nested CDP width / SKEPTIC chrome gates also run on
    the G2 follow-up paste path (``cse_session(op=followup)``), not only
    ``stage_cdp_prompt_with_skills``.
    """
    prompt_text = getattr(req, "prompt_text", None)
    prompt_uri = getattr(req, "prompt_uri", None)
    prompt_path = getattr(req, "prompt_path", None)
    if prompt_text and str(prompt_text).strip():
        text = str(prompt_text).strip()
    elif prompt_uri and str(prompt_uri).strip():
        text = _load_prompt_uri(str(prompt_uri).strip())
    elif prompt_path and str(prompt_path).strip():
        path = resolve_prompt_path(str(prompt_path).strip(), project_root_base())
        if not path.is_file():
            raise ValueError(f"prompt_path not found: {prompt_path!r}")
        text = path.read_text(encoding="utf-8")
    else:
        raise ValueError("provide prompt_text, prompt_uri, or prompt_path")
    from claude_bundles.nested_cdp_prompt_gate import (
        NestedCdpPromptGateError,
        enforce_nested_cdp_prompt_gates,
    )

    try:
        enforce_nested_cdp_prompt_gates(body=text, author_body=text)
    except NestedCdpPromptGateError:
        raise
    return text


def resolve_prompt(req: SubmitProjectAskRequest) -> list[str]:
    """Load prompt text from inline body, cortex URI, or checkout-relative path.

    When ``purpose`` is an operator-proxy mission tag, ensure the hop prompt
    (``claude_bundles.operator_proxy_mission``), skill delivery, and the
    standing handoff the prompt names. Loads the sidecar when the prompt names
    a thread id so hop fields are filled from observed text rather than left
    unspecified.
    """
    if req.prompt_text and req.prompt_text.strip():
        text = req.prompt_text.strip()
    elif req.prompt_uri and req.prompt_uri.strip():
        text = _load_prompt_uri(req.prompt_uri.strip())
    elif req.prompt_path and req.prompt_path.strip():
        path = resolve_prompt_path(req.prompt_path.strip(), project_root_base())
        if not path.is_file():
            raise ValueError(f"prompt_path not found: {req.prompt_path!r}")
        text = path.read_text(encoding="utf-8")
    else:
        raise ValueError("provide prompt_text, prompt_uri, or prompt_path")
    from claude_bundles.operator_proxy_hop_status import (
        production_standing_seams,
        standing_handoff_text_for_prompt,
    )
    from claude_bundles.operator_proxy_mission import (
        ensure_operator_proxy_mission_prompt,
        purpose_implies_mission,
    )

    if purpose_implies_mission(req.purpose, text):
        from claude_bundles.cdp_model_endpoint_staging import ephemeral_uri_prefix
        from claude_bundles.operator_proxy_mission import is_rendered_hop_prompt

        exec_id = resolve_stargate_execution_id(req)
        uri = (req.prompt_uri or "").strip()
        skip_ensure = False
        if uri and exec_id:
            owned = ephemeral_uri_prefix(exec_id).rstrip("/") + "/"
            if uri.startswith(owned) or uri.rstrip("/") == owned.rstrip("/"):
                skip_ensure = True
        if not skip_ensure and is_rendered_hop_prompt(text):
            skip_ensure = True
        if not skip_ensure:
            text = ensure_operator_proxy_mission_prompt(
                text,
                standing_handoff_text=standing_handoff_text_for_prompt(text),
                execution_id=exec_id,
                **production_standing_seams(),
            )
        from claude_bundles.cdp_model_endpoint_staging import ensure_cdp_judgment_skills
        from claude_bundles.cowork_skill_delivery import (
            extract_cdp_required_authority,
            prepend_cdp_dispatch_skills,
        )
        from claude_bundles.operator_proxy_mission import MISSION_ARRIVAL_SKILL_SLUGS

        if extract_cdp_required_authority(text) is None:
            effective = list(MISSION_ARRIVAL_SKILL_SLUGS)
            for slug in ensure_cdp_judgment_skills(None, purpose=req.purpose):
                if slug not in effective:
                    effective.append(slug)
            text, _, _ = prepend_cdp_dispatch_skills(
                text,
                effective,
                omit_slash_prefix=True,
            )
    return [text]


def resolve_stargate_execution_id(req: SubmitProjectAskRequest) -> str:
    """Return Stargate seating id for skill-delivery attest correlation.

    Prefer the explicit submit field; fall back to parsing
    ``…/ephemeral/cdp-endpoint/<id>/…`` from ``prompt_uri`` (v1 carrier).
    Empty when neither is available — keys still required present at emit.
    """
    explicit = (req.stargate_execution_id or "").strip()
    if explicit:
        return explicit
    uri = (req.prompt_uri or "").strip()
    marker = "ephemeral/cdp-endpoint/"
    if marker not in uri:
        return ""
    rest = uri.split(marker, 1)[1]
    return rest.split("/", 1)[0].strip()


def _load_prompt_uri(uri: str) -> str:
    if not uri.startswith("cortex://"):
        raise ValueError("prompt_uri must use cortex:// scheme")
    rel = uri.removeprefix("cortex://").lstrip("/")
    root = verify_harvest_root()
    path = (root / rel).resolve()
    try:
        path.relative_to(root)
    except ValueError as exc:
        raise ValueError(f"prompt_uri {uri!r} escapes CORTEX_FILES_ROOT") from exc
    if not path.is_file():
        if _is_tmp_fallback_harvest_root(root):
            raise HarvestRootMismatchError(
                f"prompt missing under tmp harvest root: {uri!r} -> {path}"
            )
        raise ValueError(f"prompt_uri not found: {uri!r} -> {path}")
    return path.read_text(encoding="utf-8")


def _seat_token_for_archive(req: SubmitProjectAskRequest) -> str:
    """Derive a stable seat token from request model/purpose (trusted submit fields)."""
    model = (req.model or "").lower()
    if "fable" in model:
        return "cdp-fable"
    if "opus" in model:
        return "cdp-opus"
    purpose = (req.purpose or "").strip().lower()
    if purpose in {"operator-proxy", "mission"}:
        return "cdp-opus"
    token = re.sub(r"[^a-z0-9]+", "-", model).strip("-")
    return token or "cdp"


def default_archive_path(
    req: SubmitProjectAskRequest,
    *,
    execution_id: str = "",
) -> str:
    """Resolve the harvest archive filesystem path for one project-ask execution.

    Consult-class mint embeds seat + **full** execution_id (not exec8 truncation)
    so dual-advisor answers cannot collide on a shared 8-hex prefix.
    """
    if req.archive_path:
        return resolve_archive_path(req.archive_path)
    root = verify_harvest_root()
    seat = _seat_token_for_archive(req)
    surface = (req.claude_surface or "cowork").strip().lower()
    project_uuid = (req.project_uuid or "").strip()
    if surface == "code":
        project_uuid = ""
    if project_uuid:
        # Project-scoped archives: seat + project UUID + execution_id (F-1b).
        exec_suffix = execution_id or "unknown"
        name = f"cdp-ask-archive-{seat}-{project_uuid}-{exec_suffix}.md"
    elif execution_id:
        name = f"cdp-ask-archive-{seat}-{execution_id}.md"
    else:
        name = f"cdp-ask-archive-{seat}-new.md"
    return str(root / "notes/system/threads" / name)


def _result_dict(result: ProjectAskResult) -> dict[str, Any]:
    return result.as_dict()


def _wake_debt_extras(registration_id: str, *, ok: bool) -> dict[str, bool]:
    if ok and registration_has_wake_debt(registration_id):
        return {"awaiting_wake_debt": True}
    return {}


def _path_to_cortex_uri(path: Path, root: Path) -> str:
    rel = path.resolve().relative_to(root.resolve())
    return f"cortex://{rel.as_posix()}"


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(65536), b""):
            digest.update(chunk)
    return f"sha256:{digest.hexdigest()}"


def resolve_content_proof_targets(
    req: SubmitProjectAskRequest,
    *,
    execution_id: str,
) -> list[tuple[Path, str]]:
    """Return filesystem paths and cortex URIs to watch for early durable proof."""
    root = verify_harvest_root()
    seen: set[Path] = set()
    targets: list[tuple[Path, str]] = []

    def _add(raw_path: Path, uri: str) -> None:
        resolved = raw_path.resolve()
        if resolved in seen:
            return
        seen.add(resolved)
        targets.append((resolved, uri))

    if req.archive_path:
        _add(Path(resolve_archive_path(req.archive_path)), req.archive_path.strip())

    default_path = Path(default_archive_path(req, execution_id=execution_id))
    _add(default_path, _path_to_cortex_uri(default_path, root))

    prompt_uri = (req.prompt_uri or "").strip()
    if prompt_uri.startswith("cortex://") and prompt_uri.endswith("-r-prompt.md"):
        review_uri = prompt_uri.replace("-r-prompt.md", "-web-anthropic-review.md")
        rel = review_uri.removeprefix("cortex://").lstrip("/")
        _add(root / rel, review_uri)

    return targets


def _build_ladder_progress(
    req: SubmitProjectAskRequest,
    *,
    execution_id: str,
) -> LadderAdvanceState:
    if not execution_id.strip():
        raise ValueError("execution_id required for dual-completion ladder (non-empty)")
    blocked_archive_paths = {
        Path(default_archive_path(req, execution_id=execution_id)).resolve(),
        *(
            {Path(resolve_archive_path(req.archive_path)).resolve()}
            if req.archive_path
            else set()
        ),
    }
    return LadderAdvanceState(
        targets=resolve_content_proof_targets(req, execution_id=execution_id),
        min_bytes=max(req.min_body, 1),
        sha256_file=_sha256_file,
        execution_id=execution_id,
        output_download_pending=should_attempt_output_download(
            harvest_source=req.harvest_source,
            expected_size=req.expected_size,
            download_output=req.download_output,
        ),
        blocked_archive_paths=blocked_archive_paths,
    )


async def run_execution(
    req: SubmitProjectAskRequest,
    *,
    execution_id: str = "",
    abort_check: Callable[[], Awaitable[bool]],
    on_registered: Callable[[str], None] | None = None,
    ladder: LadderCallbacks | None = None,
    teardown_check: Callable[[], bool] | None = None,
    on_poll_harvest: Callable[[dict[str, Any]], Awaitable[None]] | None = None,
) -> dict[str, Any]:
    """Run one registry-backed project-ask and return a terminal-shaped result dict.

    *teardown_check* reports whether the owning process is shutting down; a
    cancellation under teardown keeps the Chrome host for the successor.
    """
    holder = req.holder.strip() or "cdp-ask-satellite"
    prompts = await asyncio.to_thread(resolve_prompt, req)
    reg = await asyncio.to_thread(bind_execution_lane, req, holder=holder)
    if on_registered is not None:
        on_registered(reg.registration_id)
    on_harvest: Callable[[dict[str, Any]], Awaitable[None]] | None = None
    progress: LadderAdvanceState | None = None
    if ladder is not None:
        progress = await asyncio.to_thread(
            _build_ladder_progress, req, execution_id=execution_id
        )
        # Held-page samples only — competing connect_cdp blocked dual-completion
        # while converse held the lane (friction 25671).
        on_harvest = make_harvest_ladder_hook(callbacks=ladder, progress=progress)
    poll_banner_fields: dict[str, str] = {}
    on_harvest = _wrap_harvest_with_address(
        on_harvest,
        registration_id=reg.registration_id,
        execution_id=execution_id,
        poll_banner_sink=poll_banner_fields,
        on_poll_harvest=on_poll_harvest,
    )
    retain_host = False
    turn_ok = False
    surface = (req.claude_surface or "cowork").strip().lower()
    code_surface_extra: dict[str, Any] = {}
    effective_converse = req.converse
    run_no_project = req.no_project_uuid
    run_project_uuid = req.project_uuid
    if surface == "code":
        normalized_project_uuid = (req.project_uuid or "").strip()
        run_project_uuid = ""
        run_no_project = True
        if not req.converse:
            # Non-converse has no no-project /code compose route; use converse path.
            effective_converse = True
        if normalized_project_uuid:
            logger.warning(
                "claude_surface=code ignores project_uuid satellite_execution_id=%s project_uuid=%s",
                execution_id,
                req.project_uuid,
            )
            code_surface_extra = {"project_uuid_ignored_for_code_surface": True}
    try:
        req = await apply_project_select(req, cdp_url=reg.cdp_url)
        if surface != "code":
            run_no_project = req.no_project_uuid
            run_project_uuid = req.project_uuid
        if effective_converse:
            delete_after = (
                bool(req.delete_after) if req.delete_after is not None else False
            )
            stargate_execution_id = resolve_stargate_execution_id(req)

            compose_url, ensure_cowork = _compose_args_for_surface(req)

            async def _converse_once(model: str):
                return await run_project_conversation(
                    prompts,
                    project_uuid="" if run_no_project else run_project_uuid,
                    compose_url=compose_url,
                    model=model,
                    delete_after=delete_after,
                    cdp_url=reg.cdp_url,
                    timeout_s=max(req.timeout_s, 600),
                    min_growth=req.min_growth,
                    min_body=req.min_body,
                    ensure_cowork_auto=ensure_cowork,
                    claude_surface=surface if surface == "code" else None,
                    on_harvest=on_harvest,
                    expected_size=req.expected_size,
                    harvest_source=req.harvest_source,
                    download_output=req.download_output,
                    stargate_execution_id=stargate_execution_id,
                    satellite_execution_id=execution_id,
                    purpose=req.purpose or "ask",
                    **(
                        {"target_id": reg.target_id}
                        if getattr(reg, "target_id", None)
                        else {}
                    ),
                )

            code_surface = surface == "code"
            results, retry_meta = await run_with_overlay_retry(
                requested_model=req.model,
                run_once=_converse_once,
                error_of=lambda rs: rs[-1].error if rs else None,
                ok_of=lambda rs: bool(rs) and all(r.ok for r in rs),
                allow_family_substitution=not code_surface,
            )
            if await abort_check():
                abort_cleanup(reg, purpose=req.purpose)
                return {
                    "ok": False,
                    "status": "aborted",
                    "registration_id": reg.registration_id,
                    "error": "aborted",
                    **code_surface_extra,
                }
            last = results[-1] if results else None
            archive_uri = last.archive_uri if last else None
            if last and not archive_uri and last.body:
                if ladder and ladder.on_archiving:
                    await ladder.on_archiving()
                try:
                    archive_uri = archive_harvest(
                        body=last.body,
                        url=last.url,
                        project_uuid=last.project_uuid,
                        model=last.model,
                        attested_model=last.attested_model,
                        archive_path=default_archive_path(
                            req, execution_id=execution_id
                        ),
                        execution_id=execution_id or None,
                        stargate_execution_id=stargate_execution_id or None,
                        error_banner_text=poll_banner_fields.get("error_banner_text"),
                        error_banner_match=poll_banner_fields.get("error_banner_match"),
                        failure_error=last.error if not last.ok else None,
                    )
                except HarvestArchiveError as exc:
                    retain_host = True
                    _persist_session_address(
                        reg.registration_id,
                        last.url,
                        execution_id=execution_id,
                    )
                    logger.warning(
                        "HarvestArchiveError registration_id=%s: %s",
                        reg.registration_id,
                        exc,
                    )
                    if last.ok:
                        fail_error = str(exc)
                        stall = classify_stall_stage(str(exc))
                    else:
                        fail_error = converse_fail_error(last.error)
                        stall = converse_stall_stage(last.error, conv_ok=False)
                    return {
                        "ok": False,
                        "registration_id": reg.registration_id,
                        "archive_uri": None,
                        "results": [_result_dict(r) for r in results],
                        "body": last.body,
                        "body_len": last.body_len,
                        "url": last.url,
                        "project_uuid": last.project_uuid,
                        "project_url": last.project_url,
                        "model": last.model,
                        "attested_model": last.attested_model,
                        "error": fail_error,
                        "harvest_provenance": None,
                        "stall_stage": stall,
                        **retry_meta,
                        **poll_banner_fields,
                        **code_surface_extra,
                    }
                if not last.archive_uri and archive_uri:
                    backfilled = ProjectAskResult(
                        ok=last.ok,
                        body=last.body,
                        url=last.url,
                        project_uuid=last.project_uuid,
                        project_url=last.project_url,
                        model=last.model,
                        body_len=last.body_len,
                        delete_after=last.delete_after,
                        error=last.error,
                        archive_uri=archive_uri,
                        attested_model=last.attested_model,
                        harvest_provenance=last.harvest_provenance,
                        artifact_cards=last.artifact_cards,
                        artifact_cards_unresolved=last.artifact_cards_unresolved,
                    )
                    results[-1] = backfilled
                    last = backfilled
            conv_ok = all(r.ok for r in results)
            turn_ok = conv_ok
            await _release_f6_and_advance_proof(
                progress=progress,
                ladder=ladder,
                archive_uri=archive_uri if conv_ok else None,
            )
            fail_error = (
                None if conv_ok else converse_fail_error(last.error if last else None)
            )
            stall = converse_stall_stage(last.error if last else None, conv_ok=conv_ok)
            if is_unverifiable_stall(
                stall,
                fail_error,
                url=last.url if last else None,
                satellite_execution_id=_compose_witness_satellite_id(
                    fail_error, execution_id
                ),
            ) or (not conv_ok and is_host_lost_error(fail_error)):
                # Host loss keeps the row: execution_ladder parks it dormant and
                # resumes by chat_url instead of terminalizing (a:36969).
                retain_host = True
            _persist_session_address(
                reg.registration_id,
                last.url if last else None,
                execution_id=execution_id,
            )
            return {
                "ok": conv_ok,
                "registration_id": reg.registration_id,
                "archive_uri": archive_uri,
                "results": [_result_dict(r) for r in results],
                "body": last.body if last else "",
                "body_len": last.body_len if last else 0,
                "url": last.url if last else "",
                "project_uuid": last.project_uuid if last else "",
                "project_url": last.project_url if last else "",
                "model": last.model if last else {},
                "attested_model": last.attested_model if last else None,
                "harvest_provenance": (
                    last.harvest_provenance if last and last.ok else None
                ),
                "error": fail_error,
                "stall_stage": stall,
                **retry_meta,
                **_wake_debt_extras(reg.registration_id, ok=conv_ok),
                **poll_banner_fields,
                **code_surface_extra,
                **compose_runner_quota_fields(),
            }

        if run_no_project and not effective_converse:
            raise ValueError("no_project_uuid requires converse=true for /new consult")
        if not run_project_uuid and not run_no_project:
            raise ValueError("project_uuid required unless no_project_uuid=true")

        prompt = prompts[0]
        delete_after = bool(req.delete_after) if req.delete_after is not None else True
        archive = (
            default_archive_path(req, execution_id=execution_id)
            if delete_after
            else (resolve_archive_path(req.archive_path) if req.archive_path else None)
        )

        async def _ask_once(model: str):
            return await run_project_ask(
                prompt,
                project_uuid=run_project_uuid,
                model=model,
                delete_after=delete_after,
                cdp_url=reg.cdp_url,
                timeout_s=req.timeout_s,
                min_growth=req.min_growth,
                min_body=req.min_body,
                archive_path=archive,
                execution_id=execution_id or None,
                stargate_execution_id=resolve_stargate_execution_id(req),
                on_harvest=on_harvest,
                expected_size=req.expected_size,
                harvest_source=req.harvest_source,
                download_output=req.download_output,
                purpose=req.purpose or "ask",
                claude_surface=surface if surface == "code" else None,
                **(
                    {"target_id": reg.target_id}
                    if getattr(reg, "target_id", None)
                    else {}
                ),
            )

        result, retry_meta = await run_with_overlay_retry(
            requested_model=req.model,
            run_once=_ask_once,
            error_of=lambda r: r.error,
            ok_of=lambda r: bool(r.ok),
            allow_family_substitution=surface != "code",
        )
        if await abort_check():
            abort_cleanup(reg, purpose=req.purpose)
            return {
                "ok": False,
                "status": "aborted",
                "registration_id": reg.registration_id,
                "error": "aborted",
                **code_surface_extra,
            }
        payload = _result_dict(result)
        turn_ok = bool(result.ok)
        payload["registration_id"] = reg.registration_id
        _persist_session_address(
            reg.registration_id,
            result.url,
            execution_id=execution_id,
        )
        if not result.ok:
            payload["stall_stage"] = converse_stall_stage(result.error, conv_ok=False)
            if is_unverifiable_stall(
                payload["stall_stage"],
                result.error,
                url=result.url,
                satellite_execution_id=_compose_witness_satellite_id(
                    result.error, execution_id
                ),
            ) or is_host_lost_error(result.error):
                retain_host = True
        elif result.archive_uri and ladder and ladder.on_archiving:
            await ladder.on_archiving()
        await _release_f6_and_advance_proof(
            progress=progress,
            ladder=ladder,
            archive_uri=result.archive_uri if result.ok else None,
        )
        payload.update(retry_meta)
        payload.update(_wake_debt_extras(reg.registration_id, ok=result.ok))
        payload.update(poll_banner_fields)
        payload.update(code_surface_extra)
        payload.update(compose_runner_quota_fields())
        return payload
    finally:
        escaped = sys.exc_info()[1]
        from claude_bundles.cdp_registry.models import STATUS_TAB
        from claude_bundles.cdp_registry.tab_rows import finish_tab_on_exit

        try:
            row = cdp_registry._load_active().get(reg.registration_id)
        except Exception:
            row = None
        if isinstance(row, dict) and row.get("status") == STATUS_TAB:
            aborted = await abort_check()
            seat = houseless_seat_exit_branch(row, aborted=aborted, ended_ok=turn_ok)
            if seat is not None:
                branch = seat
            elif aborted:
                branch = "abort"
            elif retain_host or (
                escaped is not None and is_host_lost_error(str(escaped))
            ):
                branch = "retain_host"
            elif teardown_check is not None and teardown_check():
                branch = "teardown"
            elif registration_has_wake_debt(reg.registration_id):
                branch = "wake_debt"
            else:
                branch = "normal"
            await asyncio.to_thread(finish_tab_on_exit, reg, branch=branch)
        elif row is None and is_houseless_tab_registration(reg):
            logger.warning(
                "tab exit registry read failed; row left as is registration_id=%s",
                reg.registration_id,
            )
        elif (
            retain_host
            or (teardown_check is not None and teardown_check())
            or (escaped is not None and is_host_lost_error(str(escaped)))
        ):
            # Process teardown: Chrome stays up with the row still in flight,
            # so the successor process re-attaches by chat_url (a:36948 req 1).
            # Host loss raised mid-turn: keep the row (its chat_url is the
            # resume address) for execution_ladder's host_lost branch.
            pass
        elif not await abort_check():
            if not registration_has_wake_debt(reg.registration_id):
                deregister_on_exit(reg, purpose=req.purpose)


def resolve_project_root_path(raw: str) -> Path:
    """Resolve a checkout-relative or absolute prompt path under PROJECT_ROOT."""
    return resolve_prompt_path(raw, project_root_base())
