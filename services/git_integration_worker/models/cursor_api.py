"""Pydantic models for ``POST /api/v1/cursor/dispatch``."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import (
    AliasChoices,
    BaseModel,
    ConfigDict,
    Field,
    PrivateAttr,
    model_validator,
)


class CursorDispatchRequest(BaseModel):
    """Dispatch admission body — ``packet_path`` XOR ``message``."""

    model_config = ConfigDict(extra="forbid")

    thread_id: str
    model: str
    dispatch_id: str
    execution_id: str
    request_id: str | None = None
    caller_agent: str | None = None
    caller_transcript_id: str | None = Field(
        default=None,
        description=(
            "Live Cursor tab transcript id from team_dispatch generate; "
            "derives attended consume without summon_mode in the commission body."
        ),
    )
    bus_lifecycle: Literal["persistent", "ephemeral"] | None = Field(
        default=None,
        description=(
            "Agent-bus thread lifecycle for this dispatch; ``persistent`` derives "
            "durable_session in prompt-expand consume routing (CONDUCTOR_RECOMMEND)."
        ),
    )
    packet_path: str | None = None
    message: str | None = None
    handoff_contract: str | None = None
    prompt_preamble: str | None = None
    skills: list[str] | None = Field(
        default=None,
        description=(
            "Canonical skill slugs to mount for this dispatch. Staged into the "
            "dispatch HOME user layer for native Cursor discovery and invoked by "
            "prompt Use-line; see cursor_sdk_skills_mount. Stargate fail-closes on "
            "an unresolvable slug at admit."
        ),
    )
    model_knobs: dict[str, str] | None = None
    read_only: bool = False
    sdk_mode: Literal["agent", "plan"] | None = Field(
        default=None,
        validation_alias=AliasChoices("sdk_mode", "conversation_mode"),
        description=(
            "Cursor SDK conversation mode. ``plan`` runs read-only plan-first "
            "(no land claims); ``agent`` is the default implement/recon executor."
        ),
    )
    close_contract: Literal["lead", "auto"] = "auto"
    force: bool = False
    source_ref: str | None = None
    force_reason: str | None = None
    nest_under: str | None = None
    refuse_if_lease_held: bool = False
    lane: Literal["A", "B"] | None = None
    workspace: str | None = Field(
        default=None,
        description=(
            "Allowlisted satellite repo name under the projects root for "
            "per-dispatch git identity (capture, land lease, head_sha). "
            "Omit for hub ULG; control-plane (packet, SDK HOME) stays on hub."
        ),
    )
    worktree_isolated: bool = False
    worktree_path: str | None = Field(
        default=None,
        description=(
            "Branch-targeting wire surface: a checked-out worktree path becomes the "
            "write lease_key. Same path serializes per I2; distinct paths may run in "
            "parallel under the derived standard load pool. There is no branch= arg."
        ),
    )
    admitted_via: (
        Literal[
            "stargate",
            "giw_park_resume",
            "giw_await_reply_resume",
        ]
        | None
    ) = None
    work_key: str | None = None
    resume_of: str | None = None
    caller_dispatch_id: str | None = Field(
        default=None,
        description=(
            "Dispatch id of the seat admitting this request. The stdio bridge "
            "stamps it only when resume_of is set. When that id is the live "
            "non-read_only holder of this write lease, admit raises "
            "ResumeBehindCaller before insert."
        ),
    )
    continuity_root_thread_id: str | None = None
    parent_dispatch_thread_id: str | None = None
    operator_contract: str | None = Field(
        default=None,
        description=(
            "Original request.contract before handoff_contract mapping. "
            "Used by prompt-expand admit so implement→pure-mechanical wire map does "
            "not suppress enrolled-root expand."
        ),
    )
    hop_from: str | None = None
    hop_seq: int | None = Field(default=None, ge=0)
    hop_reason: (
        Literal[
            "spawn",
            "planned",
            "crash",
            "silent",
            "watchdog",
            "park_harvest",
            "cdp_probe_indeterminate",
            "producer_harvest",
        ]
        | None
    ) = None
    hop_park_release: bool = False
    claim_id: str | None = Field(
        default=None,
        description=(
            "House claim id this admit is the successor of. An unexpired "
            "claimed row with this dispatch_id does not block the work_key gate."
        ),
    )
    generation_options: dict[str, Any] | None = Field(
        default=None,
        description=(
            "Stargate relay of impresario commission envelope under "
            "generation_options.impresario when present. Omitted or null skips "
            "the conductor envelope gate at GIW admit."
        ),
    )
    wake_lane: str | None = Field(
        default=None,
        description=(
            "Opt-in operator continuity root (role:root thread id). When set, "
            "terminal closeout posts a pointer memo on that lane."
        ),
    )
    ban_override: bool = Field(
        default=False,
        description=(
            "Plan-carried model_bans waiver from team_dispatch admit "
            "(requires ban_override_reason and model_ban_override_event_id)."
        ),
    )
    ban_override_reason: str | None = Field(
        default=None,
        description="Audit reason paired with ban_override.",
    )
    model_ban_override_event_id: str | None = Field(
        default=None,
        description=(
            "Event id from dispatch.model_ban.override emitted at Stargate admit."
        ),
    )
    _workspace_inherited_from: str | None = PrivateAttr(default=None)

    @property
    def workspace_inherited_from(self) -> str | None:
        """Parent dispatch id when ``workspace`` was filled from that row.

        Present on an event means this admit inherited. Absence is evidence of
        explicit or hub-omitted workspace only on ``sdk.lane.selected``,
        ``frontier.sdk.worker.resumed``, write-lease
        ``frontier.sdk.worker.queued``, and ``sdk.park.resume_admitted``.
        Capacity-wait ``queued`` (``queued_on=capacity:…``) rebuilds the
        request from the ledger without this stamp, so absence there is not
        that evidence.
        """
        return self._workspace_inherited_from

    def stamp_inherited_workspace(
        self, parent_id: str, token: str | None = None
    ) -> None:
        """Mark ``workspace`` as filled from a parent row, not the admit wire.

        Private so a caller cannot spoof it (``extra=forbid``). Omitted from
        ``record_json`` — per-admit provenance for the events named on the
        property; not restored by ``load_promoted_request``.
        """
        if token is not None:
            self.workspace = token
        if self.workspace:
            self._workspace_inherited_from = parent_id

    @model_validator(mode="after")
    def _hop_triplet_consistency(self) -> CursorDispatchRequest:
        hop_triplet = (self.hop_seq, self.hop_from, self.hop_reason)
        if any(v is not None for v in hop_triplet) and not all(
            v is not None for v in hop_triplet
        ):
            raise ValueError(
                "hop_seq, hop_from, and hop_reason must be supplied together"
            )
        return self

    @model_validator(mode="after")
    def _resume_of_consistency(self) -> CursorDispatchRequest:
        if self.resume_of and self.nest_under:
            raise ValueError("resume_of and nest_under are mutually exclusive")
        if self.resume_of and self.resume_of == self.dispatch_id:
            raise ValueError("resume_of must not equal dispatch_id")
        return self

    @model_validator(mode="after")
    def _packet_xor_message(self) -> CursorDispatchRequest:
        has_packet = bool(self.packet_path)
        has_message = bool(self.message)
        if has_packet == has_message:
            raise ValueError("exactly one of packet_path or message is required")
        return self

    @model_validator(mode="after")
    def _lane_wire_consistency(self) -> CursorDispatchRequest:
        if self.lane == "A" and (self.worktree_isolated or self.worktree_path):
            raise ValueError(
                "lane='A' is incompatible with worktree_isolated/worktree_path"
            )
        return self


class BranchDischargeRequest(BaseModel):
    """Explicit retirement of a lane branch — the closeout's declared outcome.

    ``completing_dispatch_id`` is the dispatch posting the discharge. The
    inheritor test skips that row. Omit it when the GIW process itself holds
    ``CURSOR_SDK_DISPATCH_ID`` (the bridge harness stamps that env on the
    dispatch); the route fills the field from the env.
    """

    branch: str
    verb: Literal["landed", "discard"]
    reason: str | None = None
    completing_dispatch_id: str | None = None


class LaneWorktreeReleaseRequest(BaseModel):
    """Operator explicit release of a terminal unharvested lane worktree (AMEND-A)."""

    thread_id: str
    dispatch_id: str | None = None
    actor: str | None = None


class ParkDispatchRequest(BaseModel):
    """Body for ``POST /dispatch/{dispatch_id}/park`` — park one live dispatch.

    ``intent_id`` / ``drain_epoch`` bind the park to a manage restart intent;
    both absent means a single-dispatch park (free a slot, hand a lane over).
    """

    model_config = ConfigDict(extra="forbid")

    reason: str
    actor: str
    intent_id: str | None = None
    drain_epoch: int | None = None
    mode: Literal["cancel", "discard"] = "cancel"


class ParkForRestartRequest(BaseModel):
    """Body for ``POST /park-for-restart`` — park every live dispatch for an intent."""

    model_config = ConfigDict(extra="forbid")

    intent_id: str
    actor: str
    reason: str
    drain_epoch: int | None = None


class InjectDispatchRequest(BaseModel):
    """Body for ``POST /dispatch/{dispatch_id}/inject`` — steer inject rung-1."""

    model_config = ConfigDict(extra="forbid")

    directive: str
    reason: str
    actor: str = "steer-inject"
    ttl_s: int | None = None


class CursorDispatchStringFact(BaseModel):
    """Observed string fact (ledger status, model id, verdict, …)."""

    value: str
    source: str


class CursorDispatchCostValue(BaseModel):
    """Usage cost leaves from ``_project_usage_cost`` (never includes ``cost_source``)."""

    input_tokens: int | Literal["unknown"]
    output_tokens: int | Literal["unknown"]
    total_tokens: int | Literal["unknown"]
    total_tokens_basis: str | Literal["unknown"]
    cache_read_tokens: int | Literal["unknown"]
    cache_write_tokens: int | Literal["unknown"]
    cost_usd: float | Literal["unknown"]


class CursorDispatchCostFact(BaseModel):
    """Observed cost fact — structured leaves or the absent sentinel ``unknown``."""

    value: CursorDispatchCostValue | Literal["unknown"]
    source: str


class CursorDispatchObserved(BaseModel):
    """Terminal facts projected from the ledger row and closeout helpers."""

    status: CursorDispatchStringFact
    terminal_status: CursorDispatchStringFact
    model: CursorDispatchStringFact
    verdict: CursorDispatchStringFact
    cost: CursorDispatchCostFact
    error_code: CursorDispatchStringFact


class CursorDispatchRequested(BaseModel):
    """Admit columns only — not ``record_json.model_requested``."""

    model: str | None = None
    contract: str | None = None
    caller: str | None = None


class CursorDispatchResultSelfLink(BaseModel):
    """Root-relative ``self`` href for one dispatch result."""

    href: str


class CursorDispatchResultLinks(BaseModel):
    """Relation-keyed links; this increment carries ``self`` only."""

    self: CursorDispatchResultSelfLink


class CursorDispatchResult(BaseModel):
    """Read-only cursor-sdk dispatch result for ``GET /dispatch/{dispatch_id}``."""

    dispatch_id: str
    requested: CursorDispatchRequested
    observed: CursorDispatchObserved
    links: CursorDispatchResultLinks


class CursorDispatchResponse(BaseModel):
    """Admission acknowledgement returned before background SDK run."""

    admitted: bool
    dispatch_id: str
    thread_id: str
    model_id: str
    status: Literal["admitted", "queued", "cancelled", "completed", "failed"] = (
        "admitted"
    )
    queue_position: int | None = None
    since: str | None = None
    holder_dispatch_id: str | None = None
    holder_thread_id: str | None = None
    holder_resolved_model: str | None = None
    holder_subject_preview: str | None = None
    holder_status: str | None = None
    holder_started_at: str | None = None
    holder_last_heartbeat_at: str | None = None
    # Branch obligation, surfaced at admit so the contract and the lane's
    # outstanding residue are both visible before any work is done.
    lane_branch: str | None = None
    lane_open_debts: int | None = None
    lane_debt_branches: list[str] | None = None
    identity_class: str | None = None
    work_key_seq: int | None = None
    steer: dict[str, str] | None = None
    prompt_expand: str | None = None
    run_limits: dict[str, Any] | None = Field(
        default=None,
        description=(
            "Echo of ledger record_json.run_limits: tool_call_budget, warn_at, "
            "upstream_tool_call_limits, native_helper_enforcement."
        ),
    )
