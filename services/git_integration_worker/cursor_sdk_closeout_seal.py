"""Seal the ImplementCloseout publication surface (slice 2).

Installs ``seal()`` on the dumped closeout payload so an undeclared bare
scalar cannot publish. Called from ``_render_body`` after extras are attached.
SLOC lives here so ``cursor_sdk_closeout.py`` does not grow.
"""

from __future__ import annotations

from typing import Any

from admission_common.qualified_scalar import (
    PUBLICATION_BUILDER_CENSUS,
    SurfaceDecl,
    UnqualifiedScalarError,
    seal,
)
from universal_event_bus import Event, event_factory

from services.git_integration_worker.cursor_sdk_events import emit_frontier_event

_USAGE_SCOPE = "this dispatch token accounting"
_USAGE_AUTHORITY = "recorded"
_RUN_LIMITS_SCOPE = "tool-call budget admitted for this dispatch"
_RUN_LIMITS_AUTHORITY = "recorded"

# a:36755 / arc closeout-files-fields-need-a-scope-token — files_* answer
# authorship/ambient repo attribution; effects[] answers dispatch action movement.
FILES_ATTRIBUTION_SCOPE = "repo paths in this closeout files_* fields (authored ChangeSet and ambient movement)"
FILES_ATTRIBUTION_AUTHORITY = "recorded"
# effects[] holds dispatch-touched in-repo paths plus merged off-git deliverable URIs
# (implement_body §4.7) — not the files_* authorship / ambient ChangeSet legs.
EFFECTS_MOVEMENT_SCOPE = (
    "repo paths and off-git URIs in this closeout effects[] "
    "(dispatch action movement, not files_* authorship legs)"
)
EFFECTS_MOVEMENT_AUTHORITY = "recorded"
_FILES_LIST_KEYS = (
    "files_created",
    "files_modified",
    "files_deleted",
    "files_ambient_repo_movement",
)
_USAGE_TOKEN_KEYS = (
    "input_tokens",
    "output_tokens",
    "total_tokens",
    "cache_read_tokens",
    "cache_write_tokens",
    "reasoning_tokens",
)

# Intentionally-plain bare scalars. Count is the slice-2 halt (~15). Usage
# token counts and surface_counts are qualified at seal-prep (they have real
# scope/authority) and do not consume this list. EffectEntry.detail is a
# captured tool-argument transcript — registered via SurfaceDecl.transcript,
# not plain, so a future producer cannot smuggle a claim named ``timeout``.
_PLAIN: tuple[tuple[str, str], ...] = (
    ("schema_version", "envelope/manifest version pin, not a measurement"),
    ("public_api_changed", "boolean flag; no scoped count"),
    ("commits_ahead", "lane-B gauge; plane classifier reads presence"),
    ("commits_ahead_unfiltered", "lane-B gauge sibling"),
    ("isolation_materialized", "lane isolation bit"),
    ("landed", "land plane bit"),
    ("output_truncated", "stream cap flag on Verification"),
    ("tool_call_count", "dispatch tool-call tally attached after model_dump"),
    (
        "exit_code",
        "qualified by sibling exit_code_register (run-plane absence law)",
    ),
    (
        "wrapper_exit_code",
        "audit-only integer; no reader grades it",
    ),
    ("expected_x_mcp_count", "PropagationRow served-artifact bound"),
    ("mint_turn", "PropagationRow bus turn stamp"),
    ("force", "PropagationRow restart-drain narrowing"),
    ("allow_self_preempt", "PropagationRow restart-drain default"),
    ("revert_on_fail", "PropagationRow restart-drain fail-revert bit"),
)


def closeout_surface_decl() -> SurfaceDecl:
    """Build the closeout SurfaceDecl. Raises if the plain census exceeds 15."""
    if len(_PLAIN) > 15:
        raise RuntimeError(
            f"closeout plain census is {len(_PLAIN)}; slice 2 halt is ~15"
        )
    decl = SurfaceDecl(surface="ImplementCloseout.model_dump")
    for name, reason in _PLAIN:
        decl.plain(name, reason=reason)
    # Path-scoped: only skip ``detail`` under effects_manifest. A top-level
    # bare ``detail: 30000`` remains a published claim and is still refused.
    decl.transcript(
        "detail",
        reason="captured tool-argument transcript, not a published claim",
        under="effects_manifest",
    )
    # Unmappable SDK usage is a captured dict, not a claim. Nested ints
    # (promptTokenCount) would otherwise fail seal; the census is full.
    decl.transcript(
        "usage_raw",
        reason="unmappable SDK usage capture, not a published claim",
        under="usage",
    )
    return decl


def _qualify_bare_ints(bag: dict[str, Any], *, scope: str, authority: str) -> None:
    """Attach qualifier siblings on int/float leaves without growing the plain list."""
    for key, value in list(bag.items()):
        if key.endswith("_scope") or key.endswith("_authority"):
            continue
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            continue
        if f"{key}_scope" in bag and f"{key}_authority" in bag:
            continue
        bag[f"{key}_scope"] = scope
        bag[f"{key}_authority"] = authority


def _qualify_usage_tokens(payload: dict[str, Any]) -> None:
    """Attach QualifiedScalar siblings on usage token counts (not plain)."""
    usage = payload.get("usage")
    if isinstance(usage, dict):
        _qualify_bare_ints(usage, scope=_USAGE_SCOPE, authority=_USAGE_AUTHORITY)


def _qualify_dense_spec_valid(payload: dict[str, Any]) -> None:
    """Qualify the plan-mode density bit. A bare bool is not a plain-census slot.

    Plan closeouts attach ``dense_spec_valid`` after model_dump. The plain list
    is at the slice-2 halt (15), so the bit carries scope and authority
    siblings, same as ``authority_fork``.
    """
    value = payload.get("dense_spec_valid")
    if not isinstance(value, bool):
        return
    payload.setdefault(
        "dense_spec_valid_scope",
        "plan closeout spec density bit",
    )
    payload.setdefault("dense_spec_valid_authority", "derived")


def _qualify_read_inventory(payload: dict[str, Any]) -> None:
    """Qualify manifest-backed read evidence bits on ``read_inventory`` rows."""
    rows = payload.get("read_inventory")
    if not isinstance(rows, list):
        return
    for item in rows:
        if not isinstance(item, dict):
            continue
        if not isinstance(item.get("observed"), bool):
            continue
        item.setdefault(
            "observed_scope",
            "required_reads path evidenced by effects_manifest read-family I/O",
        )
        item.setdefault("observed_authority", "derived")


def _qualify_native_helper_attempts(payload: dict[str, Any]) -> None:
    """Qualify ``denied`` on each native_helper_attempts row."""
    attempts = payload.get("native_helper_attempts")
    if not isinstance(attempts, list):
        return
    for item in attempts:
        if not isinstance(item, dict):
            continue
        if not isinstance(item.get("denied"), bool):
            continue
        item.setdefault(
            "denied_scope",
            "the native-helper hook's decision on one Task-class attempt in this dispatch",
        )
        item.setdefault("denied_authority", "recorded")


def _qualify_open_forks(payload: dict[str, Any]) -> None:
    """Qualify blocks_implement on each open_forks row.

    Spec OPEN: lines emit a bare bool. The plain census is at the halt, so
    the bit carries scope and authority siblings on the fork dict.
    """
    forks = payload.get("open_forks")
    if not isinstance(forks, list):
        return
    for item in forks:
        if not isinstance(item, dict):
            continue
        if not isinstance(item.get("blocks_implement"), bool):
            continue
        item.setdefault(
            "blocks_implement_scope",
            "open_forks blocks_implement bit",
        )
        item.setdefault("blocks_implement_authority", "derived")


def _qualify_authority_fork(payload: dict[str, Any]) -> None:
    """Qualify the authority-fork bit. A bare bool is not a plain-census slot.

    The plain list is at the slice-2 halt (15). This flag is derived from
    open_forks, so it carries scope and authority siblings instead of a census row.
    """
    value = payload.get("authority_fork")
    if not isinstance(value, bool):
        return
    payload.setdefault(
        "authority_fork_scope",
        "open_forks kind=authority on this closeout",
    )
    payload.setdefault("authority_fork_authority", "derived")


def _qualify_surface_counts(payload: dict[str, Any]) -> None:
    """Qualify dynamic surface_counts keys — the map is unbounded, so not plain."""
    manifest = payload.get("effects_manifest")
    if not isinstance(manifest, dict):
        return
    counts = manifest.get("surface_counts")
    if isinstance(counts, dict):
        _qualify_bare_ints(
            counts,
            scope="this closeout effects_manifest surface entry counts",
            authority="derived",
        )


def _qualify_files_attribution_lists(payload: dict[str, Any]) -> None:
    """Declare scope on files_* path lists (authorship vs effects[] movement)."""
    for key in _FILES_LIST_KEYS:
        if key not in payload:
            continue
        payload.setdefault(f"{key}_scope", FILES_ATTRIBUTION_SCOPE)
        payload.setdefault(f"{key}_authority", FILES_ATTRIBUTION_AUTHORITY)


def _qualify_effects_movement_list(payload: dict[str, Any]) -> None:
    """Declare scope on effects[] (dispatch movement vs files_* authorship)."""
    if "effects" not in payload:
        return
    payload.setdefault("effects_scope", EFFECTS_MOVEMENT_SCOPE)
    payload.setdefault("effects_authority", EFFECTS_MOVEMENT_AUTHORITY)


def closeout_effects_movement_declared(payload: dict[str, Any]) -> bool:
    """True when effects[] carries the dispatch-movement scope siblings."""
    if "effects" not in payload:
        return True
    return (
        payload.get("effects_scope") == EFFECTS_MOVEMENT_SCOPE
        and payload.get("effects_authority") == EFFECTS_MOVEMENT_AUTHORITY
    )


def closeout_files_attribution_declared(payload: dict[str, Any]) -> bool:
    """True when every present files_* list carries the authorship scope siblings."""
    for key in _FILES_LIST_KEYS:
        if key not in payload:
            continue
        if payload.get(f"{key}_scope") != FILES_ATTRIBUTION_SCOPE:
            return False
        if payload.get(f"{key}_authority") != FILES_ATTRIBUTION_AUTHORITY:
            return False
    return True


def closeout_git_authorship_lists_empty(payload: dict[str, Any]) -> bool:
    """True when all files_* path lists are empty (authorship census only)."""
    for key in _FILES_LIST_KEYS:
        if payload.get(key):
            return False
    return True


@event_factory
def CloseoutSealRefused(path: str, surface: str) -> Event:  # noqa: N802
    return Event(
        signal="closeout.seal.refused",
        payload={"path": path, "surface": surface},
        scope="node",
        role="observation",
    )


def _qualify_run_limits(payload: dict[str, Any]) -> None:
    """Qualify ``run_limits`` echo ints from ``RunLimits.to_record()`` at seal-prep."""
    blob = payload.get("run_limits")
    if isinstance(blob, dict):
        _qualify_bare_ints(
            blob,
            scope=_RUN_LIMITS_SCOPE,
            authority=_RUN_LIMITS_AUTHORITY,
        )


def _qualify_run_progress(payload: dict[str, Any]) -> None:
    """Qualify run-progress numbers. The plain census is already at the halt.

    ``first_toolcall_s`` is null when no tool call succeeded, and null is not
    a bare scalar. A measured offset and ``stream_tool_call_count`` carry
    scope and authority siblings so seal accepts them without a new plain row.
    """
    if isinstance(payload.get("first_toolcall_s"), (int, float)) and not isinstance(
        payload.get("first_toolcall_s"), bool
    ):
        payload.setdefault(
            "first_toolcall_s_scope",
            "seconds from run or resume start to the first successful tool call",
        )
        payload.setdefault("first_toolcall_s_authority", "recorded")
    if isinstance(
        payload.get("stream_tool_call_count"), (int, float)
    ) and not isinstance(payload.get("stream_tool_call_count"), bool):
        payload.setdefault(
            "stream_tool_call_count_scope",
            "stream tool-call observations on this dispatch, including incomplete calls",
        )
        payload.setdefault("stream_tool_call_count_authority", "recorded")


def seal_closeout_payload(payload: dict[str, Any]) -> dict[str, Any]:
    """Run ``seal()`` on a dumped closeout. Refuses undeclared bare scalars.

    Census flip without this call is a defect — the live call is the gate.
    """
    if PUBLICATION_BUILDER_CENSUS.get("ImplementCloseout.model_dump") != "sealed":
        raise RuntimeError(
            "ImplementCloseout.model_dump census is not sealed; refuse to publish"
        )
    _qualify_usage_tokens(payload)
    _qualify_surface_counts(payload)
    _qualify_files_attribution_lists(payload)
    _qualify_effects_movement_list(payload)
    _qualify_authority_fork(payload)
    _qualify_read_inventory(payload)
    _qualify_native_helper_attempts(payload)
    _qualify_open_forks(payload)
    _qualify_dense_spec_valid(payload)
    _qualify_run_limits(payload)
    _qualify_run_progress(payload)
    try:
        return seal(payload, closeout_surface_decl())
    except UnqualifiedScalarError as exc:
        emit_frontier_event(
            CloseoutSealRefused(path=str(exc), surface="ImplementCloseout.model_dump")
        )
        raise
