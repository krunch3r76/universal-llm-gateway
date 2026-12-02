"""team_dispatch MCP relay to Stargate.

``team_dispatch(op=..., role=..., dispatch_thread_id=..., contract=..., ...)`` is
the sole agent-facing dispatch door. ``role`` selects a functional seat or API
role; each resolves its default (family, platform, model) via the ``role:{slug}``
execution contract in Cortex. Optional ``model=`` overrides within
``allowed_models``. Rosters are op-scoped (regenerate via
``scripts/gen-mcp-dispatch-role-docs`` — do not hand-edit the two lines below):

  generate/to_thread roles: reviewer, synthesizer, artisan, skeptic; auto seats: cursor-sdk
  handoff roles: web-consult, web-implement, cursor-consult, cursor-implement

Op enum: "generate" (auto result thread; on-behalf delivery), "to_thread" (reply
lands on ``thread`` via on-behalf delivery), or "handoff" (manual-seat agent-bus
thread via ``role=``).

Thin async-by-default relay: forward to Stargate, return the dispatch envelope
(execution_id, pipeline, started_at, status) immediately.

Callers:
- For ``op="generate"``: Stargate auto-provisions a result thread and posts the
  model's reply on the role's behalf; poll via ``agent_bus(tool="wait", …)`` from
  ``poll_hint`` (``pipeline(op="result")`` is metadata fallback). Do NOT instruct
  the model to "reply on this thread" — with ``mcp=true`` it self-posts on top of
  on-behalf delivery (friction #17396).
- For ``op="to_thread"``: Stargate posts the model's reply on the role's behalf
  when the dispatch completes. Read with
  fetch (headers) then ``agent_bus(tool="get", arguments={"thread": ..., "turn_numbers": [N], "projection": "full"})`` for the reply body.
- For ``op="handoff"``: poll via ``agent_bus(tool="wait", …)`` from ``poll_hint``.

Persona-free ``/api/v1/frontier/dispatch`` remains on Stargate for internal
pipeline composition only — not exposed as an MCP tool.
"""

from __future__ import annotations

import uuid
from typing import TYPE_CHECKING, Annotated, Any, Literal, get_args

import httpx
from implement_admission.impresario_critic_admit import (
    is_roleless_impresario_critic_generate,
)
from job_vocab import GENERATE_ADMITTED_JOBS, TO_THREAD_ADMITTED_JOBS
from mcp_events import record
from pydantic import Field
from transport_utils import DEFAULT_STARGATE_URL, make_async_client
from universal_logging import get_logger

from ._dispatch_caller_agent import infer_caller_agent_for_conductor
from ._frontier_intake import (
    normalize_dispatch_model,
    reject_pointer_body_on_generate,
    reject_unsupported_packet_inputs,
    require_cursor_sdk_checkout_lane,
    require_dispatch_thread_id,
    require_explicit_cursor_seat_for_handoff,
    validate_ban_override,
    validate_force,
    validate_inline_prompt_inputs,
    validate_work_key,
    validate_wrap_inputs,
)
from ._frontier_mailbox_25759_retrieval import require_mailbox_25759_retrieval_report
from ._restart_probe import annotate_unreachable_error
from ._team_dispatch_relay_recovery import (
    build_admit_pending_response,
    build_response_lost_error,
    is_admit_pending_transport,
    transport_error_code,
)

if TYPE_CHECKING:
    from fastmcp import FastMCP

logger = get_logger(__name__)

_REGISTRY_NEXT_TEMPLATE = (
    "Work registry: read team_dispatch(op=registry, work_key_prefix=<key>) before starting "
    "work on a work_key; claim with op=claim (seat_name, address) and keep it current with "
    "op=claim_update (acting-row updates require the bridge caller_dispatch_id stamp — "
    "unstamped callers get 409); this dispatch was auto-recorded as {row_id}."
)


def _registry_next_hint(*, row_id: str) -> str:
    """Operator-facing _next line after generate/to_thread admit (MCP-local copy of GIW wording)."""
    rid = str(row_id or "").strip() or "(unknown)"
    return _REGISTRY_NEXT_TEMPLATE.format(row_id=rid)


# Docstring placeholders — filled from job_vocab so the orientation surface
# cannot teach a set that admit refuses (friction a:37159).
_GENERATE_JOBS_PLACEHOLDER = "GENERATE_JOBS"
_TO_THREAD_JOBS_PLACEHOLDER = "TO_THREAD_JOBS"


def _format_team_dispatch_description(template: str) -> str:
    """Interpolate admitted job sets into the team_dispatch tool description."""
    generate = ", ".join(f"`{name}`" for name in sorted(GENERATE_ADMITTED_JOBS))
    to_thread = ", ".join(f"`{name}`" for name in sorted(TO_THREAD_ADMITTED_JOBS))
    return template.replace(_GENERATE_JOBS_PLACEHOLDER, generate).replace(
        _TO_THREAD_JOBS_PLACEHOLDER, to_thread
    )


# Gen-gated roster constants — regenerate via scripts/gen-mcp-dispatch-role-docs;
# do not hand-edit the two lines below.
_HANDOFF_ROLE_ROSTER = "web-consult, web-implement, cursor-consult, cursor-implement"
_HANDOFF_SEAT_ROSTER = "web-anthropic, cursor"

# Relay only handles admission (role contract + model admission at Stargate).
# Long-poll blocking is the caller's responsibility via pipeline(op="result").
_RELAY_TIMEOUT = 20.0


# --- density_triage cross-process drift guard (spec A1/A3; thread 3642 arc) ---
# This MCP tool surface advertises a density_triage Literal that MUST stay equal to
# the canonical accepted set in config/mcp/canonical.yaml. frontier.py cannot import
# Stargate, so it reads the canonical config directly. Enforced loudly at import;
# goes live at the next operator-approved MCP rebuild.
_DENSITY_TRIAGE_LITERAL = Literal[
    "mechanical",
    "judgment_required",
    "recon_pending",
    "cross_cutting",
    "dispatch_surface",
    "admission_path",
    "trivial",
]


def _assert_density_triage_canonical() -> None:
    """Fail loudly at import if the advertised density_triage Literal diverges from
    the canonical accepted set (or the canonical config is missing/malformed)."""
    from pathlib import Path

    import yaml  # local import: keep module import cheap and import-safe

    canonical_path = (
        Path(__file__).resolve().parents[3] / "config" / "mcp" / "canonical.yaml"
    )
    if not canonical_path.is_file():
        raise RuntimeError(
            "density_triage drift guard: canonical config not found at "
            f"{canonical_path}. config/mcp/canonical.yaml is the MCP tool-contract "
            "surface and must be present."
        )
    try:
        data = yaml.safe_load(canonical_path.read_text(encoding="utf-8")) or {}
    except Exception as exc:  # noqa: BLE001 - surface any parse failure loudly
        raise RuntimeError(
            f"density_triage drift guard: failed to parse {canonical_path}: {exc}"
        ) from exc
    try:
        accepted = data["contract_vocabulary"]["density_triage"]["accepted_values"]
    except (KeyError, TypeError) as exc:
        raise RuntimeError(
            "density_triage drift guard: key "
            "contract_vocabulary.density_triage.accepted_values missing from "
            f"{canonical_path}."
        ) from exc
    canonical_set = set(accepted)
    literal_set = set(get_args(_DENSITY_TRIAGE_LITERAL))
    if literal_set != canonical_set:
        raise RuntimeError(
            "density_triage drift guard: frontier.py Literal diverges from the "
            f"canonical set in {canonical_path}.\n"
            f"  frontier.py Literal : {sorted(literal_set)}\n"
            f"  canonical accepted  : {sorted(canonical_set)}\n"
            f"  only in Literal     : {sorted(literal_set - canonical_set)}\n"
            f"  only in canonical   : {sorted(canonical_set - literal_set)}"
        )


_assert_density_triage_canonical()
# --- end density_triage drift guard ---

_WORKER_REFUSAL_SURFACE_KEYS = (
    "queued",
    "reason_code",
    "retry_after_s",
    "resubmit",
    "fix_hint",
    "dispatch_id",
    "admitted",
)


def _surface_worker_refusal_fields(payload: dict[str, Any]) -> dict[str, Any]:
    """Project Stargate ``details`` onto the MCP envelope for worker refusals."""
    details = payload.get("details")
    if not isinstance(details, dict):
        return payload
    for key in _WORKER_REFUSAL_SURFACE_KEYS:
        if key not in payload and details.get(key) is not None:
            payload[key] = details[key]
    return payload


async def _relay(
    *,
    endpoint: str,
    body: dict[str, Any],
    record_prefix: str,
) -> dict[str, Any]:
    """Forward body to a Stargate endpoint and normalize the response envelope.

    Shared by ``team_dispatch`` generate/to_thread paths.
    The ``record_prefix`` parameter routes telemetry rows to the per-tool signal
    namespace (``mcp.team.dispatch.*`` / ``mcp.team.handoff.*``).
    """
    async with make_async_client(
        DEFAULT_STARGATE_URL, timeout=_RELAY_TIMEOUT
    ) as client:
        try:
            resp = await client.post(endpoint, json=body)
        except httpx.RequestError as exc:
            logger.error("%s relay transport failure: %s", record_prefix, exc)
            record(f"{record_prefix}.failed", error="transport")
            if endpoint == "/api/v1/team/dispatch":
                dispatch_thread_id = str(body.get("dispatch_thread_id") or "")
                if (
                    body.get("op") == "generate"
                    and dispatch_thread_id
                    and is_admit_pending_transport(exc)
                ):
                    relay_dispatch_id = str(body.get("dispatch_id") or "").strip()
                    if relay_dispatch_id:
                        return build_admit_pending_response(
                            exc=exc,
                            dispatch_id=relay_dispatch_id,
                            work_key=body.get("work_key"),
                            dispatch_thread_id=dispatch_thread_id,
                        )
                if (
                    transport_error_code(exc) == "stargate_response_lost"
                    and dispatch_thread_id
                ):
                    return build_response_lost_error(
                        exc=exc,
                        dispatch_thread_id=dispatch_thread_id,
                    )
            return annotate_unreachable_error(
                code="stargate_unreachable",
                message=str(exc) or type(exc).__name__,
                service="stargate",
            )

    try:
        payload = resp.json()
    except ValueError as exc:
        logger.error(
            "%s relay returned non-JSON response: status=%s error=%s",
            record_prefix,
            resp.status_code,
            exc,
        )
        record(
            f"{record_prefix}.failed",
            error="non_json",
            status=resp.status_code,
        )
        return {
            "error": {
                "code": f"http_{resp.status_code}",
                "message": resp.text[:500],
            }
        }

    # 5xx: upstream/infrastructure failure — bucket as `.failed`, not `.rejected`.
    # Stargate's `_error_response` issues 503s with `{"error": {...}}` JSON for
    # `pipeline_dispatch_unavailable` etc.; classifying those as `.rejected`
    # would attribute infra outages to caller misuse on dashboards.
    if resp.status_code >= 500:
        record(
            f"{record_prefix}.failed",
            error="upstream",
            status=resp.status_code,
        )
        if isinstance(payload, dict):
            return _surface_worker_refusal_fields(payload)
        return {"error": payload}

    if resp.status_code >= 400:
        if isinstance(payload, dict) and "error" in payload:
            record(
                f"{record_prefix}.rejected",
                status=resp.status_code,
                field=payload.get("field") or "",
            )
            return payload
        detail_obj = payload.get("detail") if isinstance(payload, dict) else None
        # FastAPI's `extra="forbid"` 422 emits `{"detail": [{loc, msg, type, ...}]}` —
        # `detail` is a LIST. Normalize to the `FrontierEndpointError.to_dict()`
        # envelope shape so callers parse one error format and `.rejected`
        # carries the offending field name (last element of `loc`).
        if isinstance(detail_obj, list) and detail_obj:
            violations = []
            for item in detail_obj:
                if not isinstance(item, dict):
                    continue
                loc = item.get("loc") or []
                field_i = str(loc[-1]) if loc else ""
                violations.append(
                    {
                        "field": field_i,
                        "message": item.get("msg") or "validation error",
                        "type": item.get("type") or "validation_error",
                    }
                )
            first = violations[0] if violations else {}
            field = str(first.get("field") or "")
            msg = str(first.get("message") or "validation error")
            record(
                f"{record_prefix}.rejected",
                status=resp.status_code,
                field=field,
            )
            return {
                "error": {"code": "validation_error", "message": msg},
                "field": field,
                "validation_errors": violations,
            }
        field = detail_obj.get("field", "") if isinstance(detail_obj, dict) else ""
        record(
            f"{record_prefix}.rejected",
            status=resp.status_code,
            field=field,
        )
        if isinstance(detail_obj, dict):
            return _surface_worker_refusal_fields(detail_obj)
        return {"error": payload}

    if isinstance(payload, dict) and payload.get("status") == "queued":
        record(
            f"{record_prefix}.queued",
            execution_id=payload.get("execution_id", ""),
        )
        return payload

    record(
        f"{record_prefix}.dispatched",
        execution_id=payload.get("execution_id", "")
        if isinstance(payload, dict)
        else "",
    )
    return payload


def register_frontier_tools(mcp: FastMCP) -> None:
    """Register the team_dispatch MCP tool."""

    async def team_dispatch(
        op: Literal[
            "generate",
            "to_thread",
            "handoff",
            "steer",
            "claim",
            "claim_release",
            "claim_update",
            "occupancy",
            "registry",
            "ledger",
        ],
        role: str | None = None,
        seat: str | None = None,
        dispatch_thread_id: str = "",
        model: str | None = None,
        mcp: bool | None = None,
        system: str = "",
        reasoning_effort: str | None = None,
        generation_options: dict[str, Any] | None = None,
        max_tool_turns: int | None = None,
        transcript_id: str | None = None,
        caller_agent: str | None = None,
        timeout_seconds: int | None = None,
        bus_lifecycle: Literal["persistent", "ephemeral"] | None = None,
        thread: str | None = None,
        subject: str | None = None,
        packet_path: str | None = None,
        source_ref: str | None = None,
        contract: str | None = None,
        density_triage: _DENSITY_TRIAGE_LITERAL | None = None,
        review_opt_out_reason_code: (
            Literal[
                "routine_single_subsystem",
                "suggestion_only_first_pass",
                "cost_exceeds_false_negative_risk",
            ]
            | None
        ) = None,
        auto_review_child: bool | None = None,
        model_knobs: dict[str, str] | None = None,
        reuse_thread: str | None = None,
        executor_override: str | None = None,
        executor_override_reason_code: str | None = None,
        executor_override_reason: str | None = None,
        pointer_body: str | None = None,
        prompt: str | None = None,
        sidecar_ref: str | None = None,
        tags: list[str] | None = None,
        skills: list[str] | None = None,
        server_tools: bool | None = None,
        cost_intent: Literal["deliberate_high_cost"] | None = None,
        suppress_cost_warning: bool = False,
        cost_intent_reason: str | None = None,
        spawn_review_provenance: Literal["generate_review_child"] | None = None,
        nest_under: Annotated[
            str | None,
            Field(
                description=(
                    "Parent cursor-sdk dispatch_id to park under for product-path "
                    "nesting (LIFO park stack, hard max depth 10; 11th nest → 422 "
                    "CURSOR_NEST_DEPTH_EXCEEDED). cursor-sdk-seat-only: valid only "
                    "for seat='cursor-sdk' generate/to_thread; other seats → 422 "
                    "nest_under_sdk_only."
                ),
            ),
        ] = None,
        resume_of: Annotated[
            str | None,
            Field(
                description=(
                    "Terminal parent cursor-sdk dispatch_id for SDK agent-plane "
                    "resume (same agent continues via resume_agent). Requires "
                    "reuse_thread=<parent worker thread>. XOR nest_under. "
                    "cursor-sdk-seat-only; other seats → 422 resume_of_sdk_only."
                ),
            ),
        ] = None,
        caller_dispatch_id: Annotated[
            str | None,
            Field(
                description=(
                    "Live cursor-sdk dispatch id of the seat calling "
                    "team_dispatch. Forwarded on generate when resume_of is set "
                    "and on claim_update/claim_release to GIW. The stdio bridge "
                    "overwrites a model-supplied value from CURSOR_SDK_DISPATCH_ID "
                    "for those claim ops. Omitted on to_thread."
                ),
            ),
        ] = None,
        lane: Annotated[
            Literal["A", "B"] | None,
            Field(
                description=(
                    "Lane B is the only checkout for top-level "
                    "cursor-sdk generate. Pass 'B'. Lane A is refused at "
                    "admit (422 CURSOR_LANE_A_REFUSED; the error carries "
                    "fix_hint). In-repo generates and empty files_expected "
                    "use a lane-B worktree, including plan-mode read-only "
                    "admits (sdk_mode on the wire, not an MCP param). Plan mode on lane B is "
                    "read-only and does not take the write lease. "
                    "cortex:// paths and paths outside the repo are 422 "
                    "CURSOR_LANE_B_SCOPE_REFUSED. The lane parameter is "
                    "required on top-level seat='cursor-sdk' "
                    "generate/to_thread. Distinct from dispatch_lane. "
                    "Other seats get 422 lane_sdk_only. Omit only when "
                    "nest_under or resume_of inherits parent isolation. "
                    "contract=wrap is exempt. See "
                    "agent_skill:consult-routing."
                ),
            ),
        ] = None,
        workspace: Annotated[
            str | None,
            Field(
                description=(
                    "Allowlisted satellite repo name for per-dispatch git "
                    "identity (capture, land lease, head_sha). Omit for hub "
                    "ULG; control-plane stays on hub. cursor-sdk-seat-only; "
                    "other seats → 422 workspace_sdk_only."
                ),
            ),
        ] = None,
        purpose: Annotated[
            str | None,
            Field(
                description=(
                    "CDP registry tag on model=cdp/… generate. Omitted purpose "
                    "submits as ask; that tag is not a review. Code review is "
                    "contract=code-review with purpose omitted. purpose=review "
                    "→ 422 job_unknown. Set purpose=operator-proxy with "
                    "contract=freeform or mission for operator-proxy skill-chip "
                    "inject; ignored on non-CDP models."
                ),
            ),
        ] = None,
        claude_surface: Annotated[
            Literal["cowork", "code"] | None,
            Field(
                description=(
                    "Claude product compose surface for model=cdp/… generate "
                    "(cowork default). code opens https://claude.ai/code for "
                    "project-ask submit; ignored on cursor-sdk and non-CDP."
                ),
            ),
        ] = None,
        project_uuid: Annotated[
            str | None,
            Field(
                description=(
                    "Explicit Cowork Project UUID on model=cdp/… generate; skips "
                    "the name resolve. Project precedence: project_uuid > "
                    "project_binding > claude_project_name > default Project. "
                    "Not a UUID → 422 cdp_project_uuid_invalid. Ignored on "
                    "claude_surface=code and non-CDP."
                ),
            ),
        ] = None,
        project_binding: Annotated[
            str | None,
            Field(
                description=(
                    "Key into config/cdp/projects.yaml cdp_project_bindings on "
                    "model=cdp/… generate. Stargate resolves it to the Project "
                    "UUID at admit, so no raw UUID goes in the prompt. Read only "
                    "when project_uuid is omitted; outranks claude_project_name. "
                    "Unconfigured key → 422 cdp_project_binding_missing. Ignored "
                    "on claude_surface=code and non-CDP."
                ),
            ),
        ] = None,
        claude_project_name: Annotated[
            str | None,
            Field(
                description=(
                    "Cowork Project display name on model=cdp/… generate, "
                    "resolved before compose. Lowest precedence: read only when "
                    "project_uuid and project_binding are omitted. A name the "
                    "org does not have fails the dispatch after admit (failed "
                    "reply turn), not with a 422. Omit all three fields to keep "
                    "the default Project. Continuity hops (mission_kind=hop) do "
                    "not inherit the predecessor's Project: set this or "
                    "project_binding on each hop. Ignored on claude_surface=code "
                    "and non-CDP."
                ),
            ),
        ] = None,
        parent_thread: Annotated[
            str | None,
            Field(
                description=(
                    "Bus private-request parent lane (hop/side parent) on "
                    "model=cdp/… generate. Binds cdp_ask per-lane seat_cap "
                    "admission; distinct from SDK nest_under."
                ),
            ),
        ] = None,
        mailbox_thread: Annotated[
            str | None,
            Field(
                description=(
                    "Houseless first-seat mailbox lane (numeric thread id) on "
                    "model=cdp/… generate with purpose=houseless. Resolved at "
                    "admit; carried to tab-bind registration. Distinct from "
                    "dispatch_thread_id (handoff transcript thread)."
                ),
            ),
        ] = None,
        wake_lane: Annotated[
            str | None,
            Field(
                description=(
                    "Numeric role:root thread. On seat=cursor-sdk generate, omit "
                    "it: the admit path probes the thread synchronously, and "
                    "wake_lane_unavailable / ReadTimeout is a call-shape error, "
                    "not model availability. :8 Cursor houses wake via "
                    "endpoint_wake_dispatcher -> display-chat-wake (BRIDGE_WAKE), "
                    "not watch-supervise / bus-consult watcher shells. Shape: "
                    "consult-routing § Cursor-sdk generate shape. Distinct from "
                    "parent_thread."
                ),
            ),
        ] = None,
        mission_kind: Annotated[
            str | None,
            Field(
                description=(
                    "Chrome-host lineage on model=cdp/… generate "
                    "(root|hop|side|parallel). Set hop for continuity "
                    "self-handoff so Stargate excludes the caller's own live "
                    "generate (a:37182). Ignored on non-CDP models."
                ),
            ),
        ] = None,
        predecessor_registration_id: Annotated[
            str | None,
            Field(
                description=(
                    "Hop only (mission_kind=hop): CSE registration of the seat "
                    "being replaced. Stargate excludes that seat's live "
                    "generate and still refuses any other live gate on the "
                    "lane. Ignored unless mission_kind=hop."
                ),
            ),
        ] = None,
        work_key: Annotated[
            str | None,
            Field(
                description=(
                    "Stable work identity for cursor-sdk admits (D4 grammar: "
                    "todo:, plan:, agent-bus:, packet:, friction:, decision:). "
                    "Required for write-class / Lane B. write-class is the "
                    "lane/read_only admit, including contract=freeform; it does "
                    "not select contract=implement. Allowed on every admitted "
                    "generate job."
                ),
            ),
        ] = None,
        ban_override: Annotated[
            bool,
            Field(
                description=(
                    "Waive route_policy.yaml model_bans at dispatch admit. "
                    "Requires ban_override_reason; emits dispatch.model_ban.override."
                ),
            ),
        ] = False,
        ban_override_reason: Annotated[
            str | None,
            Field(
                description=(
                    "Audit reason when ban_override=true (operator-authorized "
                    "model_bans waiver)."
                ),
            ),
        ] = None,
        force: Annotated[
            bool,
            Field(
                description=(
                    "Bypass Gates 2–4 (in-flight, branch debt, remint cap) when "
                    "true; requires force_reason. Never bypasses Gate 1 or "
                    "write-lease FIFO."
                ),
            ),
        ] = False,
        force_reason: Annotated[
            str | None,
            Field(
                description=(
                    "Audit reason when force=true (e.g. fanout:composer-ab). "
                    "Required with force."
                ),
            ),
        ] = None,
        dispatch_id: Annotated[
            str | None,
            Field(
                description=(
                    "Target cursor-sdk dispatch_id when op='steer' "
                    "(park_for_restart, cancel_discard, or inject relay to GIW)."
                ),
            ),
        ] = None,
        steer: Annotated[
            Literal["park_for_restart", "cancel_discard", "inject"] | None,
            Field(
                description=(
                    "Steer verb when op='steer'. park_for_restart parks one live "
                    "dispatch for resume; cancel_discard kills without resume; "
                    "inject deposits a mid-hop directive without cancel."
                ),
            ),
        ] = None,
        reason: Annotated[
            str | None,
            Field(
                description=(
                    "Human-readable steer reason when op='steer' (required for "
                    "park_for_restart and inject)."
                ),
            ),
        ] = None,
        directive: Annotated[
            str | None,
            Field(
                description=(
                    "Steer directive text when op='steer' and steer='inject' "
                    "(required for inject)."
                ),
            ),
        ] = None,
        ttl_s: Annotated[
            int | None,
            Field(
                description=(
                    "When steer='inject', optional spool TTL seconds (default 300). "
                    "When op='claim', house-claim TTL seconds (default 7200, "
                    "min 60, max 86400); renewed on each house poll."
                ),
            ),
        ] = None,
        claim_id: Annotated[
            str | None,
            Field(
                description=(
                    "House claim id. Required when op='claim_release'. "
                    "On op='generate', pass it inside generation_options.claim_id "
                    "so the successor admit is exempt from its own claim."
                ),
            ),
        ] = None,
        outcome: Annotated[
            Literal["completed", "failed", "withdrawn"] | None,
            Field(
                description=(
                    "Release outcome when op='claim_release': completed, failed, "
                    "or withdrawn (withdrawn cancels the claim row)."
                ),
            ),
        ] = None,
        limit: Annotated[
            int | None,
            Field(
                description=(
                    "When op='ledger', max dispatch rows returned (default 5, clamp 1..10)."
                ),
            ),
        ] = None,
        window_hours: Annotated[
            int | None,
            Field(
                description=(
                    "When op='ledger' or op='registry', roll-up window in hours "
                    "(default 24, clamp 1..168)."
                ),
            ),
        ] = None,
        seat_name: Annotated[
            str | None,
            Field(
                description="House seat label stored on op='claim' rows.",
            ),
        ] = None,
        address: Annotated[
            dict[str, Any] | None,
            Field(
                description=(
                    "Tab address on op='claim' (grok_bot+agent_id, cdp_url+target_id, "
                    "or tab_url). 422 ADDRESS_UNREACHABLE_SHAPE when invalid."
                ),
            ),
        ] = None,
        work_status: Annotated[
            str | None,
            Field(
                description=(
                    "House work status on op='claim' or op='claim_update'. "
                    "landed/abandoned on claim_update release the row."
                ),
            ),
        ] = None,
        address_patch: Annotated[
            dict[str, Any] | None,
            Field(
                description="Partial address merge for op='claim_update'.",
            ),
        ] = None,
        note: Annotated[
            str | None,
            Field(
                description="Optional status-history note on op='claim_update'.",
            ),
        ] = None,
        state: Annotated[
            str | None,
            Field(
                description="Registry filter when op='registry' (live or all; default live).",
            ),
        ] = None,
        work_key_prefix: Annotated[
            str | None,
            Field(
                description="Optional work_key prefix filter when op='registry'.",
            ),
        ] = None,
    ) -> dict[str, Any]:
        """Team-seat dispatch to Stargate. Returns `{execution_id, pipeline, started_at, status}`. Poll `agent_bus(tool="wait")` via `poll_hint`. Role-less one-shots: `pipeline(op="async", pipeline_id="chat-dispatch")`.

        **Ops:** `generate` | `to_thread` | `handoff` | `steer` | `claim` | `claim_release` | `claim_update` | `occupancy` | `registry` | `ledger`.

        **claim:** `work_key` + `thread`. Holder is `caller_agent`. Optional `seat_name`, `address`, `work_status`. 409 `WORK_KEY_HELD`. 422 `INVALID_WORK_KEY`, `INVALID_TTL`, or `ADDRESS_UNREACHABLE_SHAPE`.

        **claim_release:** `claim_id` + `outcome`∈{completed,failed,withdrawn}. 404 `CLAIM_NOT_FOUND`. 409 `CLAIM_NOT_HELD`. 422 bad outcome. On cursor-sdk stdio seats the per-dispatch MCP bridge may inject `claim_id` (bridge `CURSOR_SDK_DISPATCH_ID`) and `caller_agent` (ledger row holder) when omitted — the hub never reads that env.

        **claim_update:** `claim_id` + `caller_agent`. Patch `work_status`, `address_patch`, `note`. `work_status=landed|abandoned` releases the claim. Same bridge injection as `claim_release` when args are omitted.

        **occupancy:** `work_key`. 422 `INVALID_WORK_KEY`. Returns occupancy, not progress.

        **registry:** optional `state` (live|all), `window_hours`, `work_key_prefix`. Live claims + acting dispatches; `all` includes completed/failed/cancelled within the window. ≤5120 UTF-8 bytes (`truncated` when trimmed).

        Work registry: read `team_dispatch(op=registry, work_key_prefix=<key>)` before starting work on a work_key; claim with `op=claim` (seat_name, address) and keep it current with `op=claim_update`; `op=generate` auto-records the dispatch row.

        **ledger:** `work_key`; optional `limit` (default 5) and `window_hours` (default 24). Read-only recent dispatches + house roll-up under 5120 UTF-8 bytes.

        **Global (generate/to_thread):** exactly one of `role`|`seat` · `contract` REQUIRED (no derivation) · `dispatch_thread_id` required (exempt `contract=wrap`) · at most one explicit of `packet_path`|`prompt`|`sidecar_ref` (else latest gated bus turn on `dispatch_thread_id`) · `messages[]` ¬a param · `transcript_id` provenance-only (¬forwarded to role). MCP `contract` forwards as Stargate body `job` (generate/to_thread/handoff); `purpose` forwards as body `purpose` on generate only.

        **steer:** `dispatch_id` + `steer`∈{`park_for_restart`,`cancel_discard`,`inject`} + `reason`. `directive` required iff `inject`. `ttl_s` default 300. GIW 404/409/422/503 fail-closed. `inject`→202. `park_for_restart` keeps the inherited `execution_id` until the resume CLOSEOUT. `cancel_discard` ends the link. 503 `GIT_WORKER_DRAINING` = refused, not queued (`details.queued=false`, `reason_code=giw_draining`): resubmit once after `retry_after_s`; a 202/`status=queued` response is the only queued, do not resubmit signal.

        **handoff:** `seat`∈{`web-anthropic`,`cursor`}. Requires `subject` + (`seat`|`role`) + (`packet_path`|`source_ref`). Packet AC with no contract signal → **422 `handoff_contract_ambiguous`**. `packet_path` = repo-relative from checkout root (strip leading `universal-llm-gateway/`). `source_ref`: `todo:`|`plan:`|`plan_phase:`|`plan:{slug}/phase-N`|`agent-bus:`|`packet:`. Bare path → **422 `source_ref_unparseable`**. `pointer_body` is handoff-only.

        **generate:** On `seat=cursor-sdk`, omit `wake_lane` and do not pass `reasoning_effort`. `wake_lane_unavailable` / ReadTimeout and `reasoning_effort_not_supported` are call-shape errors, not model outages. Shape: consult-routing § Cursor-sdk generate shape. `wake_lane` remains a numeric `role:root` thread for other seats; a worker closeout pastes a pointer memo there. `contract`∈{GENERATE_JOBS}. **Code review** is this call: `op=generate`, `model` = `impresario.critic` in `config/routing/route_policy.yaml` (default `cdp/opus-5.5`; `cdp/` preferred over `anthropic/*` — no CDP host ⇒ `cdp_fail_route=anthropic` and `anthropic/claude-sonnet-5-5`), `contract=code-review`, `dispatch_thread_id`, one of `prompt`|`packet_path`|`sidecar_ref`, `reasoning_effort=high`; omit `purpose` and `role` (escalate: `cdp/fable-5.1` (consult only), then `anthropic/*` fallback). After-ship review is the same call with `contract=delivery-review`. `purpose=ask` is only the CDP submit tag when `purpose` is omitted; `purpose=review` and `role=reviewer` → 422 `job_unknown`. `contract=implement` is the materialized work-item path (`source_ref` required; the server owns the packet; inline `prompt` → 422 `inline_prompt_not_supported`). It is not a generic repo-write. An ad-hoc edit uses `contract=freeform` with `prompt` or `packet_path`, `lane=B`, and `work_key`. `wrap`/`sketch`/`conductor` are materializer contracts too (`source_ref`, no inline prompt). `wrap` forbids `packet_path`, `density_triage`, `review_opt_out_reason_code`, `auto_review_child`; `dispatch_thread_id` exempt. `seat=cursor` is handoff-only. Manual web seats → **422 `web_seat_not_generate_target`**. `model=cursor/…` still needs `lane=` or **422 `lane_required`**. Lane B is the only checkout for top-level cursor-sdk generate, including `contract=freeform` and plan-mode read-only admits. Lane A is refused at admit (422 `CURSOR_LANE_A_REFUSED`). CHECKPOINT tip: `seat=cursor-sdk`, `model=cursor/grok-4.7`, `contract=freeform`, `lane=B`, `model_knobs.fast=true`. API roles (regen `scripts/gen-mcp-dispatch-role-docs`): reviewer, synthesizer, artisan, skeptic; auto seat `cursor-sdk`.

        **Code dispatch architecture context:** a dispatch that changes repo code (write-class lane-B admits, any `contract`; fix-up and land legs) carries an `arch_context:` line in its packet or prompt pointing at `document:ulg-architecture-context` (cortex://notes/system/architecture/index.md → `agent_skill:architecture-invariants`, `agent_skill:ulg-architecture`, `rule:engineering-kernel`, vision); the worker `md_list`s each source and `md_read`s its Tag index before the first code step, and cites `[universal:*]`/`[ulg:*]` tags in its closeout. Life and non-code dispatches skip it.

        **to_thread:** `contract`∈{TO_THREAD_JOBS}. `thread` required.

        **cursor-sdk 422:** `nest_under_sdk_only`; `CURSOR_NEST_DEPTH_EXCEEDED` (depth 10, 11th refused, `retryable=false`); `resume_of_sdk_only` (XOR `nest_under`, requires `reuse_thread`); `lane_sdk_only`; `lane_required`; `CURSOR_LANE_A_REFUSED`; `CURSOR_LANE_B_WORKTREE_MISSING`; `workspace_sdk_only`; `reasoning_effort_not_supported`. `work_key` D4: `todo:`|`plan:`|`agent-bus:`|`packet:`|`friction:`|`decision:` (required on write-class / lane B; write-class is the lane admit, not `contract=implement`). Skills: **422** `skills_cursor_unresolvable` | `skills_mcp_predicated` | `cdp_skills_path_sim_rejected`. `force=true` skips Gates 2–4 only, requires `force_reason`, never Gate 1 or the write-lease FIFO.

        **Tool surface:** `mcp` None = per-model default; `False` = inline-only MCP-class. `server_tools` None = all card built-ins; `False` suppress (provider-neutral no-op). xAI: no client MCP. Anthropic: remote connector default when MCP on. `knob_resolution` reports reasoning knob outcome; no default parity claim. On `model=cursor/…` admits it is a map of knob → `{status, requested, forwarded, supported}` for each knob sent or policy-filled; `forwarded=null` means dropped, and a knob absent from the map runs at the model card default.

        «verb-orientation:team_dispatch»
        Depth: `agent_skill:cdp-operator-proxy` · `agent_skill:directive-authoring-standard` · `agent_skill:dispatch-shape` · `agent_skill:consult-posture`.
        cursor_only (fs, not on the Customize loader):
        - `dispatch-workflow` — fs(sandbox="workspaces", op="read", path="universal-llm-gateway/.cursor/skills/dispatch-workflow/SKILL.md")
        - `consult-routing` — fs(sandbox="workspaces", op="read", path="universal-llm-gateway/cursor-plugins/ulg-ecosystem/skills/consult-routing/SKILL.md")
        - `handoff-packet-authoring` — fs(sandbox="workspaces", op="read", path="universal-llm-gateway/cursor-plugins/ulg-ecosystem/skills/handoff-packet-authoring/SKILL.md")
        - `conductor` — fs(sandbox="workspaces", op="read", path="universal-llm-gateway/cursor-plugins/ulg-ecosystem/skills/conductor/SKILL.md")
        - `work-item-seed-path` — fs(sandbox="workspaces", op="read", path="universal-llm-gateway/cursor-plugins/ulg-ecosystem/skills/work-item-seed-path/SKILL.md")
        - `path-sim` — fs(sandbox="workspaces", op="read", path="universal-llm-gateway/cursor-plugins/ulg-ecosystem/skills/path-sim/SKILL.md")
        - `claude-ai-cdp-navigation` — fs(sandbox="workspaces", op="read", path="universal-llm-gateway/cursor-plugins/ulg-ecosystem/skills/claude-ai-cdp-navigation/SKILL.md")
        - `operator-proxy-substrate` — fs(sandbox="workspaces", op="read", path="universal-llm-gateway/cursor-plugins/ulg-ecosystem/skills/operator-proxy-substrate/SKILL.md")
        «/verb-orientation:team_dispatch»
        """
        prompt_input_err = validate_inline_prompt_inputs(
            op, contract, packet_path, source_ref, prompt, sidecar_ref
        )
        if prompt_input_err is not None:
            return prompt_input_err

        if op == "steer":
            if steer not in ("park_for_restart", "cancel_discard", "inject"):
                return {
                    "error": {
                        "code": "validation_error",
                        "message": (
                            "steer must be 'park_for_restart', 'cancel_discard', "
                            "or 'inject' when op='steer'"
                        ),
                    },
                    "field": "steer",
                }
            if not dispatch_id:
                return {
                    "error": {
                        "code": "validation_error",
                        "message": "dispatch_id is required when op='steer'",
                    },
                    "field": "dispatch_id",
                }
            if not reason:
                return {
                    "error": {
                        "code": "validation_error",
                        "message": "reason is required when op='steer'",
                    },
                    "field": "reason",
                }
            if steer == "inject" and not (directive and directive.strip()):
                return {
                    "error": {
                        "code": "validation_error",
                        "message": (
                            "directive is required when op='steer' and steer='inject'"
                        ),
                    },
                    "field": "directive",
                }
            steer_body: dict[str, Any] = {
                "op": "steer",
                "dispatch_id": dispatch_id,
                "steer": steer,
                "reason": reason,
            }
            if steer == "inject":
                steer_body["directive"] = directive
                if ttl_s is not None:
                    steer_body["ttl_s"] = ttl_s
            if caller_agent is not None:
                steer_body["actor"] = caller_agent
            record("mcp.team.steer.called")
            return await _relay(
                endpoint="/api/v1/team/dispatch",
                body=steer_body,
                record_prefix="mcp.team.steer",
            )

        if op in (
            "claim",
            "claim_release",
            "claim_update",
            "occupancy",
            "registry",
            "ledger",
        ):
            relay_caller_agent = caller_agent
            if op == "claim" and (not work_key or not thread):
                return {
                    "error": {
                        "code": "validation_error",
                        "message": "work_key and thread are required when op='claim'",
                    },
                    "field": "work_key" if not work_key else "thread",
                }
            if op in ("claim_release", "claim_update") and not claim_id:
                return {
                    "error": {
                        "code": "validation_error",
                        "message": f"claim_id is required when op='{op}'",
                    },
                    "field": "claim_id",
                }
            if op == "claim_release" and outcome not in (
                "completed",
                "failed",
                "withdrawn",
            ):
                return {
                    "error": {
                        "code": "validation_error",
                        "message": (
                            "outcome must be completed, failed, or withdrawn "
                            "when op='claim_release'"
                        ),
                    },
                    "field": "outcome",
                }
            if op == "occupancy" and not work_key:
                return {
                    "error": {
                        "code": "validation_error",
                        "message": "work_key is required when op='occupancy'",
                    },
                    "field": "work_key",
                }
            if op == "ledger" and not work_key:
                return {
                    "error": {
                        "code": "validation_error",
                        "message": "work_key is required when op='ledger'",
                    },
                    "field": "work_key",
                }
            claim_body: dict[str, Any] = {"op": op}
            if work_key is not None:
                claim_body["work_key"] = work_key
            if thread is not None:
                claim_body["thread"] = thread
            if claim_id is not None:
                claim_body["claim_id"] = claim_id
            if outcome is not None:
                claim_body["outcome"] = outcome
            if ttl_s is not None and op == "claim":
                claim_body["ttl_s"] = ttl_s
            if limit is not None and op == "ledger":
                claim_body["limit"] = limit
            if window_hours is not None and op in ("ledger", "registry"):
                claim_body["window_hours"] = window_hours
            if seat_name is not None and op == "claim":
                claim_body["seat_name"] = seat_name
            if address is not None and op == "claim":
                claim_body["address"] = address
            if work_status is not None and op in ("claim", "claim_update"):
                claim_body["work_status"] = work_status
            if address_patch is not None and op == "claim_update":
                claim_body["address_patch"] = address_patch
            if note is not None and op == "claim_update":
                claim_body["note"] = note
            if state is not None and op == "registry":
                claim_body["state"] = state
            if work_key_prefix is not None and op == "registry":
                claim_body["work_key_prefix"] = work_key_prefix
            if relay_caller_agent is not None:
                claim_body["caller_agent"] = relay_caller_agent
            if caller_dispatch_id and op in ("claim_update", "claim_release"):
                claim_body["caller_dispatch_id"] = caller_dispatch_id
            record("mcp.team.claim.called", op=op)
            return await _relay(
                endpoint="/api/v1/team/dispatch",
                body=claim_body,
                record_prefix="mcp.team.claim",
            )

        if op == "handoff":
            if contract == "wrap":
                return {
                    "error": {
                        "code": "validation_error",
                        "message": (
                            "contract=wrap is only valid with op='generate', "
                            "seat='cursor-sdk'"
                        ),
                    },
                    "field": "contract",
                }
            if not subject:
                return {
                    "error": {
                        "code": "validation_error",
                        "message": "subject is required when op='handoff'",
                    }
                }
            if not packet_path and not source_ref:
                return {
                    "error": {
                        "code": "validation_error",
                        "message": (
                            "at least one of packet_path or source_ref is required "
                            "when op='handoff'"
                        ),
                    }
                }
            if not seat and not role:
                return {
                    "error": {
                        "code": "validation_error",
                        "message": (
                            f"at least one of seat ({_HANDOFF_SEAT_ROSTER}) or "
                            f"role ({_HANDOFF_ROLE_ROSTER}) is required "
                            "when op='handoff'"
                        ),
                    }
                }
            _cursor_seat_err = require_explicit_cursor_seat_for_handoff(
                op=op, seat=seat, role=role
            )
            if _cursor_seat_err is not None:
                return _cursor_seat_err
            if model is not None:
                return {
                    "error": {
                        "code": "validation_error",
                        "message": (
                            f"model is not accepted when op='handoff'; select "
                            f"seat ({_HANDOFF_SEAT_ROSTER}) or shorthand role "
                            f"({_HANDOFF_ROLE_ROSTER})"
                        ),
                    }
                }
            handoff_body: dict[str, Any] = {
                "op": "handoff",
                "subject": subject,
            }
            if seat is not None:
                handoff_body["seat"] = seat
            if role is not None:
                handoff_body["role"] = role
            if packet_path is not None:
                handoff_body["packet_path"] = packet_path
            if source_ref is not None:
                handoff_body["source_ref"] = source_ref
            if contract is not None:
                handoff_body["job"] = contract
            if skills is not None:
                handoff_body["skills"] = skills
            for key, val in (
                ("executor_override", executor_override),
                ("executor_override_reason_code", executor_override_reason_code),
                ("executor_override_reason", executor_override_reason),
                ("pointer_body", pointer_body),
                ("tags", tags),
                ("caller_agent", caller_agent),
                ("bus_lifecycle", bus_lifecycle),
            ):
                if val is not None:
                    handoff_body[key] = val
            record(
                "mcp.team.handoff.called",
                role=role or "",
                seat=seat or "",
                model="",
                to_agent="",
            )
            return await _relay(
                endpoint="/api/v1/team/handoff",
                body=handoff_body,
                record_prefix="mcp.team.handoff",
            )

        # Agent substrates may be role/seat-less (model prefix selects transport).
        cursor_model_only = (
            op == "generate" and isinstance(model, str) and model.startswith("cursor/")
        )
        cdp_roleless = (
            op in {"generate", "to_thread"}
            and isinstance(model, str)
            and model.startswith("cdp/")
        )
        impresario_critic_roleless = is_roleless_impresario_critic_generate(
            op, role, seat, contract, model
        )
        if (
            not role
            and not seat
            and not cdp_roleless
            and not cursor_model_only
            and not impresario_critic_roleless
        ):
            return {
                "error": {
                    "code": "validation_error",
                    "message": (
                        "exactly one of role or seat is required when "
                        "op='generate' or op='to_thread' "
                        "(except model=cdp/… or model=cursor/…; on op=generate, "
                        "review contracts with a cloud impresario.allowed_critics "
                        "model may omit role and seat)"
                    ),
                },
                "field": "role",
            }
        if role and seat:
            return {
                "error": {
                    "code": "validation_error",
                    "message": (
                        "role and seat are mutually exclusive when "
                        "op='generate' or op='to_thread'"
                    ),
                },
                "field": "role",
            }
        if nest_under is not None and seat != "cursor-sdk":
            return {
                "error": {
                    "code": "nest_under_sdk_only",
                    "message": (
                        "nest_under is only valid for seat='cursor-sdk' generate/"
                        "to_thread dispatches (max nest depth 10, fail-closed on 11th)"
                    ),
                },
                "field": "nest_under",
            }
        if resume_of is not None and seat != "cursor-sdk":
            return {
                "error": {
                    "code": "resume_of_sdk_only",
                    "message": (
                        "resume_of is only valid for seat='cursor-sdk' generate/"
                        "to_thread dispatches (SDK agent-plane resume)"
                    ),
                },
                "field": "resume_of",
            }
        if lane is not None and seat != "cursor-sdk":
            return {
                "error": {
                    "code": "lane_sdk_only",
                    "message": (
                        "lane is only valid for seat='cursor-sdk' generate/"
                        "to_thread dispatches (explicit checkout isolation A|B)"
                    ),
                },
                "field": "lane",
            }
        if workspace is not None and seat != "cursor-sdk":
            return {
                "error": {
                    "code": "workspace_sdk_only",
                    "message": (
                        "workspace is only valid for seat='cursor-sdk' generate/"
                        "to_thread dispatches (named satellite git identity)"
                    ),
                },
                "field": "workspace",
            }
        lane_required_err = require_cursor_sdk_checkout_lane(
            op=op,
            seat=seat,
            role=role,
            model=model,
            lane=lane,
            nest_under=nest_under,
            resume_of=resume_of,
            contract=contract,
        )
        if lane_required_err is not None:
            return lane_required_err
        if role == "cursor-sdk":
            return {
                "error": {
                    "code": "role_is_not_a_seat",
                    "message": (
                        "'cursor-sdk' names an executor seat (platform=sdk), "
                        'not a functional role. Use seat="cursor-sdk".'
                    ),
                },
                "field": "role",
            }

        pointer_body_err = reject_pointer_body_on_generate(op, pointer_body)
        if pointer_body_err is not None:
            return pointer_body_err

        work_key_err = validate_work_key(work_key)
        if work_key_err is not None:
            return work_key_err

        ban_override_err = validate_ban_override(ban_override, ban_override_reason)
        if ban_override_err is not None:
            return ban_override_err

        force_err = validate_force(force, force_reason)
        if force_err is not None:
            return force_err

        # Intake normalization + validation (F16655/F16656/F16657) — see
        # tools/_frontier_intake.py. Each guard returns an error envelope the
        # caller surfaces verbatim; the model strip is applied before forwarding.
        model = normalize_dispatch_model(model)

        body: dict[str, Any] = {
            "op": op,
            "dispatch_thread_id": dispatch_thread_id,
            "system": system,
        }
        if role is not None:
            body["role"] = role
        if seat is not None:
            body["seat"] = seat
        seat_is_sdk = seat == "cursor-sdk"
        wrap_err = validate_wrap_inputs(
            op,
            contract,
            seat_is_sdk or role == "cursor-sdk",
            packet_path,
            source_ref,
            density_triage=density_triage,
            review_opt_out_reason_code=review_opt_out_reason_code,
            auto_review_child=auto_review_child,
        )
        if wrap_err is not None:
            return wrap_err
        packet_input_err = reject_unsupported_packet_inputs(
            op, contract, packet_path, source_ref, prompt=prompt
        )
        if packet_input_err is not None:
            return packet_input_err
        thread_id_err = require_dispatch_thread_id(op, dispatch_thread_id, contract)
        if thread_id_err is not None:
            return thread_id_err
        mailbox_retrieval_err = require_mailbox_25759_retrieval_report(
            op=op,
            dispatch_thread_id=dispatch_thread_id,
            contract=contract,
            prompt=prompt,
            sidecar_ref=sidecar_ref,
            packet_path=packet_path,
            generation_options=generation_options,
            seat=seat,
            work_key=work_key,
            density_triage=density_triage,
        )
        if mailbox_retrieval_err is not None:
            return mailbox_retrieval_err
        subject_ignored_on_generate = False
        if op == "generate":
            if seat_is_sdk:
                relay_dispatch_id = str(dispatch_id or "").strip()
                if not relay_dispatch_id:
                    relay_dispatch_id = str(uuid.uuid4())
                body["dispatch_id"] = relay_dispatch_id
            if thread is not None:
                return {
                    "error": {
                        "code": "validation_error",
                        "message": (
                            "thread is not allowed when op='generate' "
                            "(generate auto-provisions its own result thread)"
                        ),
                    }
                }
            # `subject` is harmless filler on generate: the result-thread subject
            # is auto-derived server-side (api_role_generate.py:
            # f"{role} generate — {request_id}"), so a caller-supplied subject
            # cannot be persisted here. Rather than hard-422 a readability label
            # (friction 19803), accept it, drop it from the forwarded body, and
            # surface a non-fatal warning on the response envelope. `thread`
            # stays rejected because it IS structurally invalid for generate.
            if subject is not None:
                subject_ignored_on_generate = True
            # cursor-sdk implement path: forward packet_path + contract so the
            # Stargate generate intercept (route.py) can route to the worker.
            # source_ref is ALSO forwarded — the first-class wrap transport
            # (todo:first-class-wrap-transport) added source_ref to
            # TeamDispatchGenerateBody so a bare source_ref (no packet_path)
            # materializes the implement packet server-side via
            # resolve_source_ref_to_packet. None-guarded, so API roles unaffected.
            if packet_path is not None:
                body["packet_path"] = packet_path
            if source_ref is not None:
                body["source_ref"] = source_ref
            if prompt is not None:
                body["prompt"] = prompt
            if sidecar_ref is not None:
                body["sidecar_ref"] = sidecar_ref
            if contract is not None:
                body["job"] = contract
            if density_triage is not None:
                body["density_triage"] = density_triage
            if review_opt_out_reason_code is not None:
                body["review_opt_out_reason_code"] = review_opt_out_reason_code
            if auto_review_child is not None:
                body["auto_review_child"] = auto_review_child
            if spawn_review_provenance is not None:
                body["spawn_review_provenance"] = spawn_review_provenance
            if reuse_thread is not None:
                body["reuse_thread"] = reuse_thread
            if nest_under is not None:
                body["nest_under"] = nest_under
            if resume_of is not None:
                body["resume_of"] = resume_of
                if caller_dispatch_id:
                    body["caller_dispatch_id"] = caller_dispatch_id
            if lane is not None:
                body["lane"] = lane
            if workspace is not None:
                body["workspace"] = workspace
            if purpose is not None:
                body["purpose"] = purpose
            if claude_surface is not None:
                body["claude_surface"] = claude_surface
            for project_key, project_val in (
                ("project_uuid", project_uuid),
                ("project_binding", project_binding),
                ("claude_project_name", claude_project_name),
            ):
                if project_val is not None:
                    body[project_key] = project_val
            if parent_thread is not None:
                body["parent_thread"] = parent_thread
            if mailbox_thread is not None:
                body["mailbox_thread"] = mailbox_thread
            if wake_lane is not None:
                body["wake_lane"] = wake_lane
            if mission_kind is not None:
                body["mission_kind"] = mission_kind
            if predecessor_registration_id is not None:
                body["predecessor_registration_id"] = predecessor_registration_id
            if work_key is not None:
                body["work_key"] = work_key
            if force:
                body["force"] = True
            if force_reason is not None:
                body["force_reason"] = force_reason
        else:
            if contract in ("implement", "wrap"):
                return {
                    "error": {
                        "code": "validation_error",
                        "message": (
                            f"contract={contract} is only valid with "
                            "op='generate', seat='cursor-sdk'"
                        ),
                    },
                    "field": "contract",
                }
            if thread is None:
                return {
                    "error": {
                        "code": "validation_error",
                        "message": "thread is required when op='to_thread'",
                    }
                }
            body["thread"] = thread
            if subject is not None:
                body["subject"] = subject
            if prompt is not None:
                body["prompt"] = prompt
            if sidecar_ref is not None:
                body["sidecar_ref"] = sidecar_ref
            body["job"] = contract
            if auto_review_child is not None:
                body["auto_review_child"] = auto_review_child
            if spawn_review_provenance is not None:
                body["spawn_review_provenance"] = spawn_review_provenance

        # Empty string ≡ absent (BIND_B); do not relay "" to Stargate.
        effort_for_relay = (reasoning_effort or "").strip() or None
        caller_agent = infer_caller_agent_for_conductor(
            caller_agent,
            contract=contract,
        )
        relay_generation_options = generation_options
        if op == "generate" and claim_id:
            top_claim = str(claim_id).strip()
            if top_claim:
                opts = dict(generation_options) if generation_options else {}
                existing = opts.get("claim_id")
                if not (isinstance(existing, str) and str(existing).strip()):
                    opts["claim_id"] = top_claim
                    relay_generation_options = opts
        for key, val in (
            ("model", model),
            ("mcp", mcp),
            ("skills", skills),
            ("server_tools", server_tools),
            ("reasoning_effort", effort_for_relay),
            ("generation_options", relay_generation_options),
            ("model_knobs", model_knobs),
            ("max_tool_turns", max_tool_turns),
            ("transcript_id", transcript_id),
            ("caller_agent", caller_agent),
            ("timeout_seconds", timeout_seconds),
            ("bus_lifecycle", bus_lifecycle),
            ("cost_intent", cost_intent),
            ("cost_intent_reason", cost_intent_reason),
            (
                "suppress_cost_warning",
                suppress_cost_warning if suppress_cost_warning else None,
            ),
            ("ban_override", True if ban_override else None),
            ("ban_override_reason", ban_override_reason),
        ):
            if val is not None:
                body[key] = val

        record(
            "mcp.team.dispatch.called",
            role=role,
            op=op,
            model=model or "",
            reasoning_effort=effort_for_relay or "",
        )
        result = await _relay(
            endpoint="/api/v1/team/dispatch",
            body=body,
            record_prefix="mcp.team.dispatch",
        )
        if (
            subject_ignored_on_generate
            and isinstance(result, dict)
            and "error" not in result
        ):
            existing = result.get("warnings")
            warnings = list(existing) if isinstance(existing, list) else []
            warnings.append(
                "subject_ignored_on_generate: `subject` is not persisted on "
                "op='generate' (the result-thread subject is auto-derived). "
                "Drop it, or use op='to_thread' to set a thread subject."
            )
            result["warnings"] = warnings
        if (
            op in ("generate", "to_thread")
            and isinstance(result, dict)
            and "error" not in result
            and "_next" not in result
        ):
            row_id = result.get("registry_row_id") or result.get("dispatch_id")
            if row_id:
                try:
                    result["_next"] = _registry_next_hint(row_id=str(row_id))
                except Exception:
                    logger.exception(
                        "team_dispatch: failed to attach work-registry _next hint"
                    )
        return result

    description = _format_team_dispatch_description(team_dispatch.__doc__ or "")
    team_dispatch.__doc__ = description
    mcp.tool(title="Team Dispatch", description=description)(team_dispatch)
