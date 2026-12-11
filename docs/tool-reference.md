# MCP Tool Reference

Detailed API docs for all primary MCP tools. Browse sections with
`fs(op="md_list", sandbox="workspaces", path="universal-llm-gateway/docs/tool-reference.md")` and read
individual tools with `fs(op="md_read", sandbox="workspaces", path="universal-llm-gateway/docs/tool-reference.md", section="<tool_name>")`.

## Dispatch-style arguments

`cortex`, `agent_bus`, `agent_bus_read`, `rag`, and `dispatch` are **dispatch-style**
tools: an outer selector (`tool` or `op`) plus an inner **`arguments` JSON-encoded
object string** — e.g. `cortex(tool="entity_get", arguments='{"entity_id": "decision:foo", "intent": "card"}')`.

## fleet_liveness

`fleet_liveness(code_ref="<sha>")` is the authority for whether services are
currently running a requested commit. It returns fresh probe evidence, the
observed code version and ancestry relation, plus the latest activation record.
`fs(op="recent_commits")`, `HEAD`, and commit timestamps remain catch-up/history
context. During migration they remain available as a **deprecated,
lower-confidence fallback** for human diagnosis, but must never produce a
validated-live claim or replace the fresh probe. Omit `code_ref` for the
existing load-surface snapshot.

The inner `arguments` is declared `type: string` **on purpose** and does not accept
a bare object. Claude.ai's MCP client silently drops optional params with
`anyOf`/`object` JSON Schema (`mcp-tool-param-types` invariant), so a union/object
`arguments` schema would make the param invisible on the primary client. This is a
ratified decision — see `decision:dispatch-arguments-string-wire-form`.

### Large or quote-heavy payloads

A failed parse (`arguments must be a JSON-encoded object string …`) is almost always
an **escaping** failure: a large payload with embedded `"`, newlines, or JSON/code
fences was hand-built into the JSON string and mis-escaped (e.g. a `session_close`
`transcript_md` or `handoff_prompt`). Do **not** re-escape by hand. Instead:

- Write the payload to a file and pass a **file-path parameter** read server-side:
  `session_close` accepts `transcript_jsonl_path`, `handoff_source_path`, and
  `source_ref` in place of inline `transcript_md` / `handoff_prompt`.
- Or use the `/agent-bus` (`scripts/agent-bus`) **direct-UDS CLI**, which bypasses
  MCP shape validation entirely.

For `team_dispatch(op="handoff")` poll loops, keep using `poll_hint.arguments_json`
(the correctly-serialized wire form) rather than `poll_hint.arguments` (the
human-readable object).

The canonical session-close trigger is a `handoff_prompt` that embeds a
`poll_hint` snippet. A continuation handoff should not carry raw poll-hint JSON at all
(see the session-close-handoff skill — handoff ≠ dispatch); when any embedded JSON/quotes
are present, pass `handoff_source_path` from the start rather than as failure recovery.
See `agent-surface/sources/session-close-handoff.md`.

## recycle_giw

`recycle_giw()` is the life-surface sliver that recycles `git_integration_worker`
over manage.sock without routing through the cursor-auto AutoJobQueue. It takes
**no parameters** — the handler cannot express any other service or manage
action. Full `manage` stays code-only.

Manage drain-gates the restart first, then escalates to the existing GIW force
path only after occupant progress goes idle (`GIW_RECYCLE_IDLE_S`, default 180s).
The gate is idle-on-no-progress, not a wall-clock completion deadline. A 202
deferred envelope with `restart_intent_id` is the success return while recycle
runs. Stage events: `manage.recycle.requested`, `manage.recycle.drain_attempted`,
`manage.recycle.escalated`, `manage.recycle.completed`.

## team_dispatch

Sole agent-facing dispatch MCP tool. `frontier_generate`, `team_generate`,
`frontier_dispatch`, `dispatch_frontier`, and `dispatch_team` are **retired**
(Phase 4/5) — use `team_dispatch` only.

For `op="generate"` (API functional roles) and `op="to_thread"`, admission is
async: returns `{execution_id, thread_id, poll_hint, output_contract=thread, …}`.
**Default:** `op="generate"` auto-provisions an agent-bus thread; poll
`agent_bus(tool="wait", …)` from `poll_hint` (primary). `pipeline(op="result")`
remains available for execution metadata/content. Reasoning transparency is
returned as `knob_resolution`; inspect `status`, `parity`, and `notes`.
For `team_dispatch(op="handoff")` only: returns synchronously with
`{thread_id, to_agent, push_reminder, result_handle, poll_hint}` — **no**
`execution_id`; poll with `agent_bus(tool="wait", …)` from `poll_hint`.

| Tool | Use for | Required args | Role injection |
|---|---|---|---|
| `team_dispatch` | **API consult** (`op=generate\|to_thread`): `reviewer`, `gatherer`, `synthesizer`, `artisan`, `skeptic` (+ optional `model=` within `allowed_models`). **Manual-seat handoff** (`op=handoff` only): `web-consult`, `web-implement`, `cursor-consult`, `cursor-implement` | `op`, `role`, `contract`, `dispatch_thread_id` for generate/to_thread; + `subject` and **at least one of** `source_ref` \| `packet_path` for handoff | yes (generate/to_thread); handoff resolves seat only — no model dispatch |

`op` values (`team_dispatch`):
- `"generate"` — **default bus mode** for API roles: auto-provisions thread +
  `output_contract=thread`; poll `poll_hint` (agent-bus wait). `cursor-sdk` uses
  the dedicated SDK orchestrator (same bus default). **`seat=cursor-sdk` is the
  default transport for bound mechanical implement** (`source_ref=todo:{slug}` +
  `contract=implement`, auto Composer, no IDE pickup) — the `cursor-implement`
  handoff is the operator-attended fallback. Materialization reads todo attributes;
  the implement materialized packet MUST be dense (Composer executes mechanically);
  a determinate, pre-authored task may instead run via `contract=freeform` or
  `contract=sketch` (judgment / recon scaffold) or
  `contract=mechanical` with `prompt`, `packet_path`, `sidecar_ref`, or (when none
  of those are supplied) context on `dispatch_thread_id` — still explicit +
  bounded — § General execution lane. `source_ref` on mechanical is 422.
  Legacy: `packet_path` + `contract=implement`. See skill `consult-routing` §
  Implement lane — source_ref.
- `"to_thread"` — bus mode when caller already owns `thread`; Stargate posts the
  role's reply on its behalf after dispatch completes.
- `"handoff"` (**team_dispatch only**) — manual-seat handoff (`web-consult` → `web-anthropic`, `web-implement` → `web-anthropic` (bound implement), `cursor-consult` / `cursor-implement` → `cursor`). Legacy aliases `claude-web` / `claude-cursor` still resolve. Creates an agent-bus thread with a packet pointer synchronously. Returns `{thread_id, subject, to_agent, resolved_handoff_seat, handoff_contract, handoff_contract_source, push_reminder, result_handle, handoff_status, poll_hint}`. No model dispatch; web seats need operator push; Cursor seats need opening the thread in the IDE.

See skill `consult-routing` § team_dispatch / direct vs bus mode for decision rules.

### `team_dispatch`

Use for team role consults. Stargate resolves the role's default model,
enforces `allowed_models` / `allowed_options` from the `role:{slug}` Cortex
entity, assembles birth + briefing + continuation, and rejects violations before dispatch.

| Arg | Type | Description |
|---|---|---|
| `op` | `"generate"\|"to_thread"\|"handoff"` | Output channel |
| `role` | API (`generate`/`to_thread`): `reviewer`, `gatherer`, `synthesizer`, `artisan`, `skeptic`. Handoff only: `web-consult`, `web-implement`, `cursor-consult`, `cursor-implement` | Functional role roster only — **not** a substrate selector. SDK peer slug via `role=` → 422 `role_is_not_a_seat` (use `seat=`). Seat aliases like `claude-web` → 422 `handoff_role_invalid`. **`skeptic`**: default `xai/grok-4.7` (MCP-capable standard card) — pre-stage context on `dispatch_thread_id`; admission returns `capabilities.inline_only` / `capabilities.mcp_enabled`. |
| `seat` | Auto-dispatch (`generate`/`to_thread`): `cursor-sdk`. Handoff: manual bus seats (`web-anthropic`, `cursor`, …) — not auto seats | Mutually exclusive with `role` on generate/to_thread. SDK implement peer: `seat=cursor-sdk`. `op=handoff` + auto seat → 422 `seat_not_manual`. **`seat=cursor` on `op=generate`** is invalid (handoff seat — use `seat=cursor-sdk` for Cursor-substrate workers). |
| `lane` | `"A"\|"B"` | **Required** on top-level `seat=cursor-sdk` generate/to_thread unless `nest_under`/`resume_of` inherits (422 `lane_required` if omitted). In-repo implement → `B`. Bind-only / bus-only / CHECKPOINT tip author → **`A`** + reason in brief. See skill `consult-routing` § cursor-sdk checkout lane. |
| `read_only` | `bool\|None` | **Optional** on `op="generate"` and `op="to_thread"` with `seat=cursor-sdk` only; other seats → 422 `read_only_sdk_only`. `read_only=true`: write-lease exemption plus tool-level enforcement — SDK file-mutation tools removed from the agent toolset, gateway MCP tools outside the read-only allow-list refused before execution, no other MCP servers declared in the dispatch HOME (`todo:dispatch-read-only-mutation-prevention-verify`). Shell is **not** restricted (unresolved); web fetch/search not restricted; no sandbox or filesystem isolation — not full isolation. Omit or unset → forwarded as false (unchanged default). `read_only=true` with `contract=implement` → 422 `persona_violation`, field `read_only`. Not a conversation mode — there is no `sdk_mode` / `conversation_mode` field on `team_dispatch`. |
| `contract` | `"freeform"\|"mechanical"\|"sketch"\|"implement"\|"wrap"\|"conductor"\|"code-review"\|"delivery-review"\|"check-review"\|"confer"\|"investigate"` | **Required** for `op="generate"`/`op="to_thread"`. Admitted generate set is `GENERATE_ADMITTED_JOBS` in `libs/job_vocab/records.py`. `freeform` (residual consult / CDP judgment — no server materialization), `sketch` (recon / ask scaffold — GIW auto-invokes reasoning-posture + hypothesize-simulate), `conductor` (orchestrator spawn — materializer, `source_ref`, no inline prompt), `mechanical` (deterministic write loop), `implement` (bound implement — default via `source_ref=todo:{slug}` server materialization on `seat=cursor-sdk`; legacy `packet_path` escape-hatch), `wrap` (materialize-only, no Composer spawn; requires `source_ref`, forbids `packet_path`). `to_thread` admits only `freeform`, `mechanical`, `sketch`, `implement`. Retired `none`, `pure-mechanical`, and `consult` are `job_unknown` — use `freeform`, `mechanical`, and `confer`. |
| `dispatch_thread_id` | `str` | Compaction key for server-owned thread persistence (`thread:dispatch:{id}`). Stable per arc/session. When no explicit `packet_path`, `prompt`, or `sidecar_ref` is supplied, context falls back to this thread's latest role-addressed turn. Unused by `op="handoff"`. |
| `thread` | `str\|None` | Required when `op="to_thread"` — agent-bus thread ID |
| `subject` | `str\|None` | Bus reply subject (`to_thread`); required packet subject (`handoff`) |
| `model` | `str\|None` | Optional override; must be in persona's allowed set. Unused by `op="handoff"`. |
| `system` | `str\|None` | Extra caller-supplied system text appended during persona assembly |
| `reasoning_effort` | `str\|None` | Provider-native reasoning effort. Accepted values: `none`, `minimal`, `low`, `medium`, `high`, `xhigh`, `max`. Provider support varies (see `docs/thirdparty/{provider}/upstream` for the documented surface — e.g. OpenAI accepts `none/low/medium/high/xhigh`; Anthropic adaptive accepts `low/medium/high/xhigh/max`; Gemini 3 accepts `minimal/low/medium/high`). reasoning_effort is a portable intent label, not cross-provider semantic parity: the same value resolves to different provider-native shapes per value_kind. Unsupported-at-model values raise a ProtocolError (G9 reject-loudly) before dispatch — they are never silently dropped. Inspect the actual native resolution via the dispatch-envelope knob_resolution / member_knob_resolution echo (or resolve_dispatch()). |
| `caller_agent` | `str\|None` | Dispatch provenance |
| `timeout_seconds` | `int\|None` | Pipeline wall-clock cap |
| `mcp` | `bool\|None` | MCP-class tools only (client loop + remote connector). `None` = per-model default; `False` = inline-only (no MCP-class tools). Does not govern provider server-side built-ins — see `server_tools`. |
| `skills` | `list[str]\|None` | Unified skills input path; capability-selected delivery. Supported on `op=generate` and `op=to_thread`. On `op=handoff`, supported for MCP packet seats and `web-anthropic` only — slugs merge into packet `<invariants>` as **entity pointers** (not Use lines); unknown slugs or unsupported `to_agent` → 422 `skills_handoff_unsupported`. Non-handoff endpoints emit Use lines only on claude.ai (CDP) and Cursor IDE / `cursor-sdk`; other API/Layer-A paths emit entity pointers. Roleless CDP (`model=cdp/…`): Claude slugs (`shared_sync`) prepended as leading `/<slug>\\n` manifest lines (not typed); satellite attaches each via composer **+ → Skills → pick**. Non-Claude skills inlined at top. Hybrid `Use the …` is escape-only. **CDP always merges** `reasoning-posture` into effective `skills=` (including `freeform` / `sketch` / omitted `skills` — `decision:reasoning-frontier-skill-pair`). **Cursor-sdk generate** (`seat=cursor-sdk`, any `team_dispatch` caller): GIW preamble auto-invokes `Use the reasoning-posture skill` on non-mechanical contracts (`freeform`, `sketch`, `conductor`); skip `implement` / `mechanical` and quick (`answer` / `execute` / `propagate`). `skills=` mounts on top of that: Stargate resolves each slug to a filesystem body at admit (422 `skills_cursor_unresolvable` on an unknown or body-less slug), GIW stages it into the dispatch HOME `.cursor/skills/` for native discovery under `setting_sources="all"`, and emits the `Use the <slug> skill` line; census-resident slugs are left in place. Per-slug outcome on `frontier.sdk.worker.skills.mounted`. **Handoff** consult / judgment: enrich inserts the same Use-line into `<invariants>`; skip implement. |
| `server_tools` | `bool\|None` | Provider server-side built-ins. Omit = ALL card-derived built-ins; `False` suppresses card-derived provider built-ins. Independent of `mcp`. |
| `source_ref` | `str\|None` | Admission ref (`todo:{slug}`, `plan:{slug}`, `plan_phase:{slug}[/phase-N]`, `agent-bus:N#turn-N`, `packet:{path}`). On `op="generate"` with `seat=cursor-sdk`: drives `contract=implement` and `contract=wrap` — Stargate resolves `normalize → materialize → validate_packet` server-side from the source entity's **attributes** (`files_expected`, `acceptance_criteria`, `required_skills`, gate keys); the `source_uri` spec body is fingerprinted via `content_hash`, never content-read. On `op="handoff"`: same normalize/materialize path; **preferred for the implement lane** (`cursor-implement` / `web-implement`). `agent-bus:N` is gated unless an explicit `#turn-N` resolves it; `task:`/`project:` are grammar-excluded (containers, not dispatchable). Relay pass-through — the MCP client does NOT resolve it. |
| `packet_path` | `str\|None` | Explicit file-backed prompt/instruction source for `op="generate"`; mutually exclusive with `prompt` and `sidecar_ref`. Honored for `contract=freeform`, `sketch`, `mechanical`, and `implement` (legacy hand-authored escape-hatch; implement also runs implement-ready gate). For `mechanical`, omitting `packet_path`/`prompt`/`sidecar_ref` falls back to the latest `dispatch_thread_id` turn; `source_ref` is 422 `handle_forbidden`. Default implement path is `source_ref`. On `op="handoff"`, it is the hand-authored alternative to `source_ref`; both-present triggers the existing drift guard. |
| `prompt` | `str\|None` | Atomic inline brief for `op="generate"`/`op="to_thread"` consult contracts. Preferred for short self-contained briefs because it cannot desynchronize from the dispatch call. Mutually exclusive with `packet_path`, `sidecar_ref`, and `source_ref`; rejected on `implement`, `wrap`, and `handoff`. |
| `sidecar_ref` | `str\|None` | Atomic file-backed brief reference (`cortex://` or `workspaces://`) for `op="generate"`/`op="to_thread"` consult contracts. Preferred for long briefs. Same exclusivity/contract rules as `prompt`. |
| `purpose` | `str\|None` | **CDP generate only** (`model=cdp/…`). Registry/mission tag forwarded to the satellite (default `ask` when omitted). Set `operator-proxy` or `mission` for operator-proxy skill-chip + seat-map inject (`operator_proxy_mission.py`). Ignored on non-CDP models. |
| `claude_surface` | `"cowork"\|"code"\|None` | **CDP generate only** — `code` targets claude.ai/code compose when allowed. Route policy `config/routing/route_policy.yaml` key `claude_code_dispatch`: `prohibit` (default when absent) → 422 `CLAUDE_CODE_DISPATCH_PROHIBITED`; `allow` → admit on claude.ai/code; `chat` → a `code` request is admitted on chat/cowork instead. Admit 202 carries `claude_surface_requested`, `claude_surface_effective` (`"cowork"` or `"code"`, never null; omitted caller value reports effective `"cowork"`), and `claude_surface_redirect` only when `code` was redirected to cowork. |
| `pointer_body` | `str\|None` | `op="handoff"` only — override the pointer turn body (≤25 lines) |
| `tags` | `list[str]\|None` | `op="handoff"` only — bus thread tags (default: `["agent:{to_agent}", "type:handoff", "contract:{handoff_contract}"]`). Caller-supplied tags are preserved; `contract:{value}` is appended if absent |
| `seat=cursor-sdk` (op=generate) | — | **Default transport for bound mechanical implement.** SDK auto substrate; default delivery=thread; general-execution via `contract=freeform|mechanical` with `prompt`, `packet_path`, `sidecar_ref`, or `dispatch_thread_id` context when those are omitted (packet/prompt/sidecar wins over the thread); `contract=sketch` via `source_ref` only (inline handles 422); implement via `source_ref=todo:{slug}` + `contract=implement` (server materialization + implement-ready gate; legacy `packet_path` escape-hatch); materialize-only via `contract=wrap` + `source_ref`; poll via `poll_hint` (agent-bus), not `pipeline(op=result)`. **Dense attributes required** for implement (Composer executes mechanically). `cursor-implement` handoff = operator-attended fallback |
| `op=handoff, seat=cursor-sdk` | — | **Rejected** — 422 `seat_not_manual` (use `op=generate, seat=cursor-sdk`) |

**`op="generate"` / `op="to_thread"` — admission guard for web/manual seats:**

Roles or seat slugs that resolve to a manual-handoff profile (`manual_handoff=true`,
e.g. `claude/web`, `grok/web`) are rejected **before** dispatch with 422
`web_seat_not_generate_target` — including when `model=` is supplied explicitly.
Valid generate roles: API-default roster slots (`reviewer`, `gatherer`,
`synthesizer`, `artisan`, `skeptic`). Invalid: seat slugs (`claude-web`, `web`),
web-default roles (`web-consult`, `web-implement`), and Cursor handoff-only roles
(`cursor-consult`, `cursor-implement`). web-anthropic doing local file work should
use `fs` directly; peer consult → `team_dispatch(op=generate, role=…)` with optional `model=`.

**Future (`claude/web-auto`, Track 1 proposal — P0 gate green):** an unattended
`op=generate` path for `web-consult` / `web-implement` via a dedicated MCP worker + service
token is proposed (deck `tmp/prompts/web-generate-substrate/`). The P0 gate is proved —
`scripts/web-automation-substrate-smoke.py` validates headless vortex MCP auth + bus closeout
(env: `WEB_AUTOMATION_MCP_TOKEN`, `VORTEX_MCP_URL`; exit 0 → P1 densify unblocked, thread 1600).
P1+ is **not landed**: continue using the manual `claude/web` handoff (`web-consult` /
`web-implement` + operator push) until the `claude/web-auto` profile ships.

**`op="handoff"` — manual-seat handoff primitive** (dispatching agent → web or Cursor IDE):

Pick a **functional role**; seat and contract resolve together. Manual seats admit
only handoff on `team_dispatch` (not `generate`).

| Intent | Role | Seat | Operator |
|--------|------|------|----------|
| Web consult / dialectic | `web-consult` | `web-anthropic` | push bus message |
| Cursor consult / architecture | `cursor-consult` | `cursor` | open IDE thread |
| **Bound implement** (→ Cursor) | `cursor-implement` | `cursor` | open IDE thread |
| **Bound implement** (→ Web) | `web-implement` | `web-anthropic` | push bus message |

**Bound implement has two seats** (response `handoff_contract=implement` when the request sets
`contract=implement`; seat picks the surface, not a retired role slug): `seat=cursor, contract=implement` → seat
`cursor` (open IDE thread), and `seat=web-anthropic, contract=implement` → seat `web-anthropic` (operator push).
Both require acceptance criteria in `<task_guidance>`; the implement guardrails (acceptance-criteria lint,
implement pointer line, `contract:implement` tag) key on `handoff_contract` from the typed `contract` + seat,
not on role name alone. Distinct from
the `*-consult` reasoning roles (the role supplies no contract — with `contract` omitted,
`handoff_contract` comes from `source_ref` / packet `contract:` or is `absent`; the role
alone cannot raise the implement guardrails). `model` and `handoff_contract` are not accepted on the handoff request — pick the
slug whose `{platform}-{contract}` encodes your intent. Web-native bound work without a
fresh-thread handoff: `Pick up todo:{slug}` (loads `implement-todo` skill).

See `projects/.cursor/rules/handoff-dispatchers.mdc` (§ web-claude for `seat=web-anthropic, contract=confer`, §
`cursor-claude` for `seat=cursor, contract=confer`); consult index skill `consult-routing`.

Creates an agent-bus thread (e.g. `web-consult` / `web-implement` → `web-anthropic`,
`cursor-consult` / `cursor-implement` → `cursor`)
and returns `{thread_id, subject, to_agent, resolved_handoff_seat, handoff_contract,
handoff_contract_source, push_reminder, result_handle, handoff_status,
poll_hint}` synchronously — no model is dispatched and no `execution_id` is minted.
(`resolved_handoff_seat` aliases `to_agent`; `handoff_contract_source` is one of
`explicit_param`, `source_ref_dispatch_lane`, `packet_frontmatter`, or `absent` —
a roster role does not supply a default job.)
`result_handle.kind` is `"agent_bus_thread"` (authoritative for retrieval — use
`agent_bus`, not `pipeline(op="result")`). Initial `handoff_status` is
`awaiting_first_reply`. `poll_hint` carries `tool` (`"wait"`), `arguments` (object,
human-readable), and `arguments_json` (string — **use this** for MCP `agent_bus`
calls; see skill `dispatch-shape`). Re-call with `wait_seconds` until
`status` is `complete`. Web seats start after the operator pushes the bus
message; Cursor seats start when the operator opens the thread in the IDE. The
endpoint enforces that the role resolves to a manual-handoff seat
(`delivery=manual, manual_handoff=true`); API-dispatchable roles (reviewer, gatherer, etc.)
are rejected with `handoff_requires_web_seat` 422.

**Self-handoff:** a manual seat may call `op="handoff"` with the matching roster
role (`web-anthropic` → `seat=web-anthropic, contract=confer` or `seat=web-anthropic, contract=implement`; `cursor` → `seat=cursor, contract=confer` or `seat=cursor, contract=implement`) to open
a new agent-bus thread with packet-booted context. This is **supported** — distinct
from `op="generate"` to the same seat (422 `web_seat_not_generate_target`).
Authority: `projects/.cursor/rules/handoff-dispatchers.mdc` § Self-handoff;
skill `consult-routing`.

The pointer body defaults to the standard ≤25-line pointer template (see
`projects/.cursor/rules/handoff-dispatchers.mdc` and the durable packet skeleton
`.cursor/skills/handoff-packet-authoring/SKILL.md`)
(packet path + six-block enumeration + reply instruction). Caller may supply
`pointer_body` override up to 25 lines. Longer overrides are rejected 422.

Caller **must** write the packet file before calling handoff; only a pointer is posted
to the bus. `push_reminder` in the response carries the formatted push instruction
when the handoff thread stays open and web must act (see `agent-bus-push-reminder_ulg.mdc`).

**Canonical retrieval** (submit → handle → wait):

1. `team_dispatch(op="handoff", ...)` → read `result_handle`, `handoff_status`, `poll_hint`.
2. Surface `push_reminder` to the operator; wait for push.
3. `agent_bus(tool="wait", arguments=poll_hint.arguments_json)` — or build the same
   string from `poll_hint.arguments` / `result_handle` fields (`thread`, `after_turn`,
   `completion=first_reply_from` or `proof_reply_from` for CDP handoffs, `from_agent`).
   Re-call with `wait_seconds` 0 (snapshot) or up to 300 (server-side block) until
   `complete=true` and `status=complete`. Prefer `poll_hint.arguments_json` —
   Cursor-IDE seats receive `wait_seconds=0`; web/API keep 60 (life MCP
   client ceiling; friction 24081 + Fable observe 2026-08-03).
   Attended spinner >5 min on wait → interrupt and re-poll with `wait_seconds=0`.

`agent_bus(tool="fetch")` is a **fallback** for manual inspection of thread turns —
not the primary handoff poll path.

**Handoff response fields** (beyond the core `{thread_id, subject, to_agent, …}` set):

| Field | When present | Meaning |
|---|---|---|
| `materialization_mode` | `source_ref` handoffs | `auto` (server materialized packet from source entity), `hand_authored` (caller `packet_path` only), or `hand_authored_traced` (both `source_ref` and `packet_path` with hash guard). |
| `implement_spec_hash` | Bound implement / traced handoffs | Server-stamped hash of the normalized implement spec (`sha256:…`). |
| `materialization_present` | `source_ref` materialize lane only, on miss | `false` when the materialized packet path is absent at the executor workspaces root (G-b probe). Omitted when probe passes. Handoff still admits (200) — graded warn, not 422. |
| `warnings` | Non-empty admission warnings | Includes `materialization.executor_absent: …` on G-b probe miss. Merged with packet validation warnings. |

Cross-mount probe activation: set Stargate env `HANDOFF_EXECUTOR_WORKSPACES_ROOT` to the
executor's workspaces mount when it differs from Stargate's write root. Unset (default) probes
the write root — zero regression on shared-mount deployments.

**Anti-patterns** (handoff):

- Calling `pipeline(op="result", execution_id=...)` — handoff returns no `execution_id`.
- Polling the agent-bus "most recent thread" instead of the returned `thread_id`.
- Client-side MCP poll loops or Stargate wait proxies — use one `agent_bus(wait)` per check.
- Treating `model=` on `team_dispatch` as spawning a web session (web seats reject generate).

Examples:

```python
# Generate — pre-stage context on dispatch_thread_id, then dispatch
team_dispatch(
    op="generate",
    contract="freeform",
    dispatch_thread_id="cursor-2026-06-02-design-review",
    reasoning_effort="high",
    max_tool_turns=25,
    caller_agent="cursor",
)

# Bus mode — agent posts reply to thread 123
team_dispatch(
    op="to_thread",
    contract="freeform",
    dispatch_thread_id="cursor-2026-06-02-design-review",
    thread="123",
    subject="Design review",
    reasoning_effort="high",
    max_tool_turns=25,
    caller_agent="cursor",
)

# Handoff mode — fresh-WEB dispatch to web-anthropic; operator push required
team_dispatch(op="handoff", seat="web-anthropic", contract="confer",
              packet_path="universal-llm-gateway/tmp/reviews/<task>-web-anthropic-packet.md",
              subject="<Task> handoff — <subject>")
# → {thread_id, subject, to_agent: "web-anthropic", push_reminder,
#     result_handle, handoff_status: "awaiting_first_reply", poll_hint}
# poll_hint.tool == "wait"; poll_hint.arguments_json is the MCP wire form
agent_bus(tool="wait", arguments=poll_hint.arguments_json)  # not poll_hint.arguments (object)

# Equivalent literal (web/API poller — 60s block). Cursor-IDE seats: wait_seconds=0.
agent_bus(tool="wait", arguments='{"thread": "<thread_id>", "after_turn": 1,
  "wait_seconds": 60, "completion": "first_reply_from", "from_agent": "web-anthropic"}')

# Handoff mode — dedicated Cursor thread (e.g. Opus); attend in IDE — no web push
team_dispatch(op="handoff", seat="cursor",
              packet_path="universal-llm-gateway/tmp/reviews/<task>-cursor-packet.md",
              subject="<Task> handoff — <subject>")
# → {to_agent: "cursor", push_reminder mentions Cursor / agent-bus}

# Bound implement (→ Cursor) — open IDE thread; PREFER source_ref (Stargate materializes the packet)
team_dispatch(op="handoff", seat="cursor", contract="implement",
              source_ref="todo:<slug>",   # primary; Stargate normalize→materialize from the todo spec
              subject="Implement <task>")
# → {to_agent: "cursor", handoff_contract: "implement", push_reminder mentions Cursor}
# (Legacy hand-authored alternative: packet_path="…/<task>-implement-packet.md")

# Bound implement (→ Cursor SDK) — DEFAULT; auto Composer, no IDE pickup
# In-repo implement uses lane B. lane="A" only with a one-line reason.
team_dispatch(op="generate", seat="cursor-sdk", contract="implement", lane="B",
              source_ref="todo:<slug>", dispatch_thread_id="<arc-id>")
# → poll agent_bus(wait) from poll_hint; server materializes from todo attributes
# (Legacy hand-authored alternative: packet_path="tmp/reviews/<task>-implement-packet.md")

# Bound implement (→ Web) — operator push; web-anthropic implements via fs
team_dispatch(op="handoff", seat="web-anthropic", contract="implement",
              source_ref="todo:<slug>",
              subject="Implement <task>")
# → {to_agent: "web-anthropic", handoff_contract: "implement", push_reminder mentions web push}
```

Chat-Completions-only OpenAI search models (`openai/*-search-api`) are rejected
on dispatch. Use `pipeline(op="run"|"async", pipeline_id="chat-dispatch", …)` for those.

**Provider-specific consult without handoff** — pick an API role and optional
`model=` override (must be in the role's `allowed_models`):

```python
# GPT review (default reviewer model) — pre-stage context on dispatch_thread_id
team_dispatch(op="generate", contract="freeform", dispatch_thread_id="arc-123")

# Grok consult
team_dispatch(op="generate", contract="freeform", model="xai/grok-4.7",
              dispatch_thread_id="arc-123")
```

## panel_dispatch

Consensus panel helper — the **default transport for ≥2-family material decisions**
(hard triggers in `consensus-steelman-posture` §1). Fans out `skeptic` + `reviewer`
(optional `synthesizer`) via `team_dispatch` admission; returns `panel_executions`
for Menu D asserts. **Always steelman live options first**; run the panel when the
material gate fires — not only on explicit operator request. Read
skill `consensus-steelman-posture` before use. Adjudicating-caller review +
`panel_adjudication_artifact` remain NON-offloadable after the helper returns.

| Arg | Type | Description |
|---|---|---|
| `messages` | `list[dict]` | Latest user turn(s) per member — same compaction contract as `team_dispatch` |
| `dispatch_thread_id` | `str` | Server-owned compaction key (required) |
| `disposition` | `"panel"` | Must be `panel` |
| `include_synthesizer` | `bool` | Optional gemini tiebreaker |
| `poll` | `bool` | Block-poll each `execution_id` when true |
| `wait_seconds` | `int` | Per-member poll wait when `poll=true` (capped at 60) |
| `caller_agent` | `str\|None` | Dispatch provenance (forwarded to each member) |
| `system` | `str\|None` | Extra caller-supplied system text for all members |
| `reasoning_effort` | `str\|None` | Requested reasoning knob; actual resolution is reported in `member_knob_resolution`. No parity claim by default. |
| `generation_options` | `dict\|None` | Uniform provider pass-through; use only cross-provider-safe keys |
| `max_tool_turns` | `int\|None` | Tool-loop cap per member |
| `transcript_id` | `str\|None` | Provenance-only session id per member (not forwarded to models) |
| `timeout_seconds` | `int\|None` | Pipeline wall-clock cap per member |
| `source_ref` | `str\|None` | Workspaces-relative packet path or URI; read at admission and inlined into the first user message |
| `panel_request_id` | `str\|None` | Opt-in idempotency key; same id + equivalent inputs within dedupe window returns prior envelope without a second paid fan-out |

**Idempotency (`panel_request_id`):**
- Optional opt-in key. A repeat call with the same `panel_request_id` and equivalent inputs within the dedupe window (default 10 min) returns the prior dispatch envelope (`idempotency_hit: true`) without a second paid member fan-out. Omit it to force a fresh dispatch — the panel is stochastic, so intentional reruns require a new/rotated id (or no id).
- Equivalent inputs = `messages`, `dispatch_thread_id`, `disposition`, `include_synthesizer`, `system`, `source_ref`, `reasoning_effort`, `generation_options`, `max_tool_turns`, `timeout_seconds`. `poll`, `wait_seconds`, `caller_agent`, `transcript_id` do **not** affect dedupe identity.
- Reusing a `panel_request_id` with **changed** inputs returns `validation_error` (`idempotency_conflict`).
- On a hit with `poll=true`, the stored execution_ids are polled fresh (re-attach), so a client that lost the original response can recover live status without re-paying.
- Usage: have your client wrapper set a stable `panel_request_id` (e.g. derived from `dispatch_thread_id` + a task hash) so its own retries dedupe.

**Returns:** `submission_plan` (role, model, execution_id, dispatch_key per member);
reasoning transparency as `member_knob_resolution` per panel member;
`status` ∈ `{dispatched, partial, complete, failed}` — `dispatched` when `poll=false`
(members admitted, caller polls via `pipeline(op=result, ...)`); when `poll=true`:
`partial` if any member still running (includes `do_not_resubmit: true` and
`in_flight_execution_ids`), `complete` when all members succeeded, `failed` when
all terminal but ≥1 member failed — never bare pipeline `running`;
`member_status` maps each role to `{complete, running, failed}`;
aggregate `tokens_in` / `tokens_out` summed across polled members;
inspect `member_knob_resolution[*].status`, `parity`, and `notes`.

**Wire shape:** each member relay is a `team_dispatch(op=generate)` body. `model` is
omitted for role-default members (`skeptic`, `synthesizer`); `reviewer` carries an
explicit override. Auditability is via the returned `member_models` / `panel_families`
envelope and Menu D assert stamp — not wire-pinned models.

**Capability envelope:** `panel_capabilities` maps each member role to effective
`inline_only`, `mcp_enabled`, `tool_surface`, and `resolved_model` (mixed tiers:
skeptic + reviewer MCP-capable (grok-4.7 standard card)). Each member `dispatches` entry may also
carry `capabilities` from team_dispatch admission.

**Generate-only by design:** no `op=to_thread` or `op=handoff` fan-out — member outputs
must be polled and lead-adjudicated (Guard 2) before any bus delivery or conclusion.

**Timeout stack (4 layers — team-dispatch pipeline):**

| Layer | Knob | Default | Scope |
|-------|------|---------|-------|
| pipeline overall | `options.timeout_seconds` (= body `timeout_seconds` pass-through) | 14400 | whole pipeline |
| SSE overall (remote MCP) | `context.options.timeout_seconds`; fallback `REMOTE_MCP_OVERALL_TIMEOUT_S` | 300 | one provider SSE call |
| respond step | `steps.respond.timeout_seconds` | **1200** | the `respond` step |
| concurrency lock | `concurrency.timeout_seconds` on `dispatch:{dispatch_thread_id}` | **1200** | lock wait per member key |

Panel defaults: per-member `dispatch_thread_id` suffix (`{base}:{role}`) for true parallelism;
failure detection is event-based (observability), not timeout fast-fail.

`extra_members` is a **library-only** hook on `agent_seat.panel_dispatch.resolve_panel_members`;
the MCP `panel_dispatch` tool intentionally does not expose it — the MCP surface stays a
fixed roster (`skeptic` + `reviewer` [+ `synthesizer`]).

The legacy `agent_consult` overflow tool was removed (2026-06); use
`panel_dispatch` for ≥2-provider panels or explicit `team_dispatch` per role.

## dispatch

Call any non-primary tool by name. The advertised MCP catalog is intentionally
lean (cortex, agent_bus, fs, dispatch, tool_search, retrieve); everything else
lives in the overflow registry and is invoked through `dispatch`.

Discovery flow: use `tool_search(query="...")` first to obtain the tool name
and a ready-to-paste `dispatch_template`, then call `dispatch` with that
template. The model holds the returned template in working memory across
subsequent turns — no need to re-search the same tool.

### Dispatchable tools

The demoted set covers pipelines, dispatch surfaces (team/frontier/grok),
service control (`manage`), observability/debugging, data (`sql`, `rag`,
`web_fetch`, `web_search`), session boot (`cortex_brief`, `boot_inspect`),
code quality (`quality_gate`), private domain tools (`tools.local/`), plus
low-level filesystem helpers used internally by the `fs` wrapper. Use
`tool_search` to enumerate — the manifest is auto-derived at startup and
doesn't drift.

### Example

```
tool_search(query="restart service")
# → dispatch(tool="manage", arguments='{"action": "<value>", ...}')
dispatch(tool="manage", arguments='{"action": "sync_restart", "service": "mcp"}')

tool_search(query="poll pipeline result")
dispatch(tool="pipeline", arguments='{"op": "result", "execution_id": "...", "wait_seconds": 60}')
```

## project_ask

**Removed from MCP `tools/list`.** Product CDP consults use
`team_dispatch(model=cdp/opus-5|cdp/fable|…)`. Warm paste / attended resolve use
`cse_session(op=followup|resolve_attended)`. Admission/busy uses
`manage(action=busy_status)`. IF6 / satellite-direct submit is CLI
(`scripts/cortex/claude-ai-sync-jupiter project-ask`). Do not call `project_ask`.

The `cdp-ask` satellite (`libs/cdp_ask/`) and CLI still exist. MCP no longer
relays `submit` / `poll` / `abort` / `active_work`.

Satellite env remains `PROJECT_ASK_URL` (typically `:8770`). NEVER curl localhost
`:8765` (web-fetcher) for `/v1/project-ask/*`.

## cse_session

**Life + code primary** — CSE provenance, harvest, hop-pair paste, warm followup,
and attended resolve via the `cdp-ask` satellite. Thin httpx relay from MCP.

`paste` = hop-pair / grant (`/v1/cse-session/paste`). `followup` = warm wake into
a retained or dormant Cowork CSE (`/v1/project-ask/followups`). Do not unify them.

Ops: `provenance`, `harvest`, `paste`, `followup`, `resolve_attended` (typed `op`;
per-op catalog rows in `config/mcp/canonical.yaml`). `paste` requires explicit
target identity (`chat_url` or `registration_id`); hop-pair or explicit `grant` authorization;
idempotent replay via `idempotency_key`. Receipt never implies ACK or release.

See `agent_skill:claude-ai-cdp-navigation` for call-time doctrine.

## rag_search

**Sole primary MCP/agent surface** for RAG. Returns raw context chunks with
source labels for the agent to cite, gate (lawyer-stance), reason over, and
synthesize. `rag_search_preview` provides bounded snippets for Cursor UIs.
`rag(op="search")` relays to pipeline `rag-search`.

### Surface hierarchy
- `rag_search` / `rag(op="search")`: only agent surface.
- `rag_search_preview`: bounded exploration (5 chunks default, truncated snippets; follow up with `rag_get_chunks`).

### Query language

Queries **must be natural language**. Boolean operators do not work — the pipeline
uses embedding-based (semantic) retrieval. A query like
`steelmanning OR "intellectual courage" OR "radical honesty"` gets embedded as a
single vector; the embedding model treats `OR` as a literal word, producing a
muddled average that degrades the primary retrieval signal.

**Instead:**
- **Multi-agent mode:** run one `rag_search` call per concept in parallel (one per
  sub-agent). Each gets a clean embedding and results are synthesized by the caller.
- **Single-agent mode:** phrase it as a natural language question covering all concepts
  (`"What does the research say about steelmanning, intellectual courage, and radical
  honesty?"`). The internal query rewriter and sparse retrieval pool handle
  decomposition.

### Args

| Arg | Type | Description |
|---|---|---|
| `query` | str | Natural language search query — REQUIRED |
| `top_k` | int | Max chunks after RRF merge (default 20; use 25-30 for exploration, 5-10 for focused lookups) |
| `limit` | int\|None | Alias for `top_k` (ergonomics for MCP/dispatch paths; error on conflict) |
| `scope` | str\|list\|None | Named scope filter: single string, comma-separated string, or list. Call `rag_list_scopes()` for valid names. |
| `prefix` | str\|list\|None | Source path prefix filter. Mutually exclusive with `scope`. |
| `mapped` | bool | Default `false`. When `true`, exact `(scope, query)` lookup against `config/mcp/rag_mapped_index.yaml` serves a durable pack body through the identical search envelope; miss (or multi/missing scope) falls through to live `rag-search`. |
| `hyde_enabled` | bool\|None | Folded into `step_overrides.generate_hyde.enabled` on the `rag-search` relay. |
| `rerank_enabled` | bool\|None | Folded into `step_overrides.rerank.enabled`. |
| `catalog_retry_enabled` | bool\|None | Folded into `step_overrides.fetch_scope_catalog_retry.enabled`. |
| `step_overrides` | object\|None | Request step enablement for `rag-search` (`{step: {enabled: bool}}`). |
| `skip_steps` | list\|None | Step names to disable on `rag-search`. |
| `search_id` | str\|None | Poll handle from an earlier `in_flight` envelope. When given, every other argument is ignored except `projection` and the call attaches to that search. |
| `projection` | str\|None | `full` (default) returns assembled chunk `context`. `compact` omits full `context` and returns a ≤4500-byte JSON envelope with top-three per-chunk `context_preview`, retrieval signals (`weak_match`, `top_relevance`, truncated `retrieval.chunks[]`), and optional `chunks_truncated` when tail chunk rows were dropped for the byte budget — re-issue with the same `search_id` and `projection=full` for chunk text. |

### Parallel calls and the `in_flight` handle

Parallel `rag_search` calls are safe and are the recommended way to cover several
concepts (see Query language). Each call is admitted to an in-flight registry on
the MCP server (`tools/_rag_inflight.py`):

- **Identical requests share one backend search.** Same normalized `query` +
  `scope`/`prefix` + `top_k` ⇒ one `rag-search` run; later callers attach
  (`attached: true`) and receive the same result. Re-issuing a search is
  therefore harmless — it never starts a second backend run.
- **Every envelope carries `search_id`** (`"rs-…"`), including errors.
- **Bounded wait.** A call waits up to `MCP_RAG_SEARCH_WAIT_S` (default 90 s,
  under the 120 s MCP client idle wall). If the search is still running it
  returns, with no `error` key:

  ```
  {"status": "in_flight", "pipeline": "rag-search", "search_id": "rs-…",
   "elapsed_s": 90.2, "wait_budget_s": 90.0, "poll": "<recipe>"}
  ```

  **A wait that ended is not a failed search.** The backend search continues.
  Poll with `rag(op="search", arguments='{"search_id": "rs-…"}')` or re-issue
  the identical call; both attach to the running search.
- **Result cache.** A finished successful search is served from cache for
  `MCP_RAG_SEARCH_RESULT_TTL_S` (default 600 s) as `cache_hit: true`. A failed
  search — the future raised, or the envelope is `retryable` / carries
  `scope_rejection_reason: scope_catalog_unavailable` or
  `retrieval_rejection_reason: retrieval_unavailable` — is kept only
  `FAILED_RESULT_TTL_S` (30 s), then the key is free. A re-issue after a
  catalog or retrieval transport failure starts a new search; it is not replayed
  for 10 minutes.
  Unknown/expired `search_id` ⇒ `{"error": "Unknown or expired search_id …"}`.
- Backend concurrency is capped at `MCP_RAG_SEARCH_WORKERS` (default 8) worker
  threads; Stargate's model gates queue beyond that.

Events: `mcp.rag.search.attached`, `mcp.rag.search.wait.exceeded`,
`mcp.rag.search.cache.hit` (alongside the existing `mcp.rag.pipeline.*`).

### Mapped packs (`mapped=true`)

Discover keyed packs with ``rag(op="list_mapped")`` — returns
``{status, entries, count, note}``. Each ``entries[]`` row has ``scope``,
``query``, and an ``activate`` recipe **without** pack ``uri`` values
(optional ``label``/``genre`` only when present on the index). Top-level
``note`` states activation is search-only (``mapped=true``) — do not
fs-read pack bodies. Then activate with
``rag(op="search", mapped=true, scope=…, query=…)`` using the exact keys
from the catalog. Live corpus search stays ``mapped=false`` (omit the param).
Missing/unreadable index → empty ``entries`` (not a hard error) with the
same ``note``.

Dispatcher/orchestrator path for curated writing-sample injects. Pack files are
**pure `context` bodies** (Source / Body evidence blocks only — no frontmatter).
Retrieval metadata comes from the index entry. Envelope keys match live success
exactly (`status`, `pipeline`, `content_length`, `duration_s`, `context`,
`retrieval`); mapped vs live is recorded only in `mcp.rag.mapped.hit` /
`mcp.rag.mapped.miss` events (not in the envelope). Match is exact on normalized
`(scope, query)` (lowercase, strip, collapse whitespace) — not embedding-fuzzy.

### Returns

On success:

```
{"status": "ok", "pipeline": "rag-search", "content_length": <int>,
 "duration_s": <float>, "context": "<assembled context with source labels>",
 "search_id": "rs-…", ["attached": true], ["cache_hit": true],
 "retrieval": {
   "resolved_scope": "...",
   "scope_confidence": 1.0,
   "chunks_found": <int>,
   "scope_rejected": false,
   "scope_source": "default_scope" | "classifier" | "user_override" | "prefix_override",
   "auto_classified": false,
   "scope_key": "...",
   "chunks": [{"rank": 1, "chunk_id": "<content_hash[:8]>", "source": "<path>",
               "prior_score": 0.91, "ce_score": 0.87, "final_score": 0.89}, ...],
   "top_relevance": 0.87,
   "weak_match": false,
   "weak_match_threshold": 0.3,
   "rerank_status": "ok",
   "weak_match_basis": "cross_encoder",
   ...
 }}
```

- **`retrieval.chunks[]`**: one row per chunk in `context` order (`rank` 1 =
  first chunk). `prior_score` is the fused retrieval score (rank-relative, not a
  distance). `ce_score` is the cross-encoder relevance probability (sigmoid,
  0–1) for the reranked head (`rerank_max_candidates`, default 14); tail chunks
  carry `prior_score` only. `final_score` is the fused value that decided the
  bounded re-order. Gate on `ce_score` / `top_relevance`; do not read
  `prior_score` as relevance.
- **`weak_match`**: `true` when `top_relevance < weak_match_threshold`
  (`pipeline_options.rerank_weak_match_threshold`, default `0.3`) — the whole
  set is weakly related to the query; cite nothing from it as support without
  reading it. `null` when no cross-encoder scored the set. Read it with
  `weak_match_basis`: `cross_encoder` means the null-or-bool came from those
  scores; `none` means it did not, and a null is not evidence the corpus is weak.
- **`rerank_status`**: `ok`, `skipped_small_set` (generative mode, ≤3 chunks),
  `disabled`, `fallback_score_count_mismatch`, `partial_window_failures:<n>`,
  or `error`. `rerank_error` is set on the mismatch and on a cross-encoder
  request failure (`rerank_request_failed`). A request failure returns the
  prior order with `rerank_status: error` instead of failing the whole search.
- **`retrieval`** (scope fields): compact scope metadata from the rag-search retrieve step.
  Tool `scope` maps to `pipeline_options.scope_override`. Tool `top_k` maps to
  `pipeline_options.rag_max_chunks` when it is not 20 (the pipeline default).
  Raw `scope` / `top_k` keys are not the pipeline contract.
  `auto_classified` is `true` only when `scope_source=classifier` (LLM scope
  prediction ran). The MCP primary path uses the direct pipeline
  (`scope_source=default_scope` for unscoped calls). Mapped hits use
  `scope_source=user_override` (or the index entry's value).
- **`scope_note`**: present on unscoped success/empty paths when
  `scope_source` is `default_scope` or `classifier` (static advisory).
- **`empty_reason`** (accepted-scope zero yield): when `chunks_found=0` and the
  scope was not rejected, the envelope carries `empty_reason` so authors do not
  treat `status: ok` + the no-results sentinel as a missing corpus or a
  transport outage. Values: `index_miss` (every query succeeded, RAG `/search`
  returned no hits), `index_miss_partial` (some queries failed and survivors
  returned nothing), `junk_filtered` (noise filter removed every hit),
  `filtered` (other post-RRF caps wiped the set), `retrieval_skipped`
  (`needs_retrieval=false`), `out_of_scope` (classifier skip), `unreported`
  (older pipeline omitted a reason — not a confirmed miss). Absent when chunks
  were returned or when a rejection/transport reason already explains the empty.
- **Scope rejections.** `invalid_scope_override`, `invalid_predicted_scope`,
  and `scope_confidence_below_threshold` stay `status: ok` with the no-results
  sentinel in `context` and `scope_rejected: true`. `scope_catalog_unavailable`
  and `retrieval_unavailable` are transport failures: the tool retries the
  pipeline once for catalog outage, and if `/scopes` is still down the envelope
  is `status: error`, `retryable: true`, with no `context`. When every
  retrieval query fails (RAG `/search` down) the envelope is likewise
  `status: error`, `retryable: true`, with `retrieval_rejection_reason:
  retrieval_unavailable` and no `context`. Neither shape is an empty corpus.
  Both use the 30 s failure cache, not the 600 s success cache. A
  last-known-good catalog up to 300 s old is served when a refresh fails, so a
  brief `/scopes` timeout does not reject known scopes while search is down.

On error: `{"error": "<message>"}` plus optional `scope_note` and `retrieval`
when the pipeline completed with metadata before failing content assembly.
A catalog outage uses `status: error` and `retryable: true` as above, not this
empty-content shape.

### Direct pipeline callers

When calling Stargate `/v1/chat/completions` with `model=rag-search`, pass
`pipeline_options.include_retrieval_metadata: true` to receive the same fields
under top-level `pipeline.retrieval` (MCP `rag_search` maps this to
top-level `retrieval`). `scope` on the tool is `scope_override` on the
pipeline; `top_k` other than 20 is `rag_max_chunks`.

## rag_recon

`rag(op="recon")` — labeled, **multi-theme** corpus recon that persists durable
markdown sidecars. The multi-theme front-end for a recon arc (cheap-recon ladder):
where `rag_search` is a single one-off query, `rag_recon` runs scoped searches for
N themes, renders one sidecar per theme, and writes them through a `DurableSink` so
the results become resolvable evidence URIs (citeable in `evidence_uris`, e.g. on a
skeptic-ratification or implement-ready assertion).

### Args

| Arg | Type | Description |
|---|---|---|
| `label` | str | Recon label — slugified into the sidecar path. REQUIRED (e.g. `todo:<slug>`). |
| `themes` | list[dict] | One or more theme objects. REQUIRED, non-empty. |
| `top_k` | int | Max chunks per theme query after RRF merge (default 20). |
| `durable_sink` | str\|None | Backend override: `auto` (default), `cortex`, `filesystem`, `null`. |

Each **theme object**:

| Key | Type | Description |
|---|---|---|
| `name` (or `theme`) | str | Theme name — slugified into the sidecar filename. REQUIRED. |
| `scopes` | list[str] | Named RAG scopes to search (`rag_list_scopes` for valid names). REQUIRED. |
| `queries` | list[str] | Natural-language queries run against the theme's scopes. REQUIRED. |

### Durable sink selection

The backend is resolved once per call (`durable_sink` arg → `DURABLE_SINK` env →
`~/.gateway/stargate.yaml` `durable_sink:` → `auto`):

- **`auto`** — probe cortex; if reachable use cortex, else fall back to filesystem
  (if `DURABLE_SINK_FS_ROOT` / config root is set), else `null`. `fallback_used=true`
  and a `warning` are surfaced when it degrades to null.
- **`cortex`** — explicit; **errors** (`refusing silent NullSink`) if cortex is
  unreachable rather than silently dropping evidence.
- **`filesystem`** — requires a configured root (`DURABLE_SINK_FS_ROOT` env or
  `durable_sink.filesystem_root` in `stargate.yaml`); writes `file://` sidecars.
- **`null`** — recon runs, no sidecar is written, no evidence URI returned.

### Returns

```
{"status": "ok", "label": "<label>",
 "themes": [{"theme": "<name>", "query_count": <int>, "chunks_found": <int>,
             "uri": "cortex://notes/system/recon/<label>/<theme>.md",
             "sha256": "<hex>", "location": "cortex|filesystem"}],
 "selected_backend": "cortex|filesystem|null",
 "selection_reason": "explicit_config|auto_probe_ok|auto_probe_failed_fallback",
 "cortex_probe_status": "ok|unreachable|not_probed",
 "fallback_used": <bool>, "duration_s": <float>,
 "evidence_uris": ["cortex://notes/system/recon/<label>/<theme>.md", ...]}
```

`evidence_uris` is present only when ≥1 sidecar was written. On null fallback a
`warning` field explains the missing `cortex://` URIs. Per-theme failures carry an
`error` key on that theme entry without aborting the other themes. Top-level
`{"error": ...}` is returned only for input/precondition failures (empty `label`,
empty `themes`, or `durable_sink="cortex"` while unreachable).

### Example

```
rag(op="recon", arguments='{
  "label": "todo:cortex-full-breadcrumb-revision-type",
  "themes": [
    {"name": "entity-get-intent",
     "scopes": ["docs/architecture"],
     "queries": ["how does entity_get intent=full assemble superseded rows?"]},
    {"name": "supersede-write-path",
     "scopes": ["docs/architecture"],
     "queries": ["where are supersede writes stamped with metadata?"]}
  ],
  "durable_sink": "auto"
}')
```

## cortex

Cortex knowledge system — entities, assertions, relationships, edges, journals.

### Operations

| Op | Args | Description |
|---|---|---|
| `entities` | type?, limit? | List entities |
| `entity_get` | entity_id, include_edges?, edge_limit? | Get entity with assertions + relationships. Pass `include_edges=true` to also return `reasoning_edges` (active session edges). `edge_limit` defaults to 20. |
| `entity_create` | id, type, name, description?, workflow_state?, notes?, aliases?, attributes?, source_uri?, content_hash? | Create entity (409 if exists). Option-C traits (`confidence_band`, `lifecycle`, `adoption`) are derived at birth — set via `entity_update` after create (422 if passed on create). |
| `entity_update` | entity_id, name?, description?, workflow_state?, confidence_band?, lifecycle?, adoption?, notes?, aliases?, attributes?, source_uri?, content_hash? | Update mutable fields. Trait write surface: `confidence_band`, `lifecycle`, `adoption`. null clears; omit leaves untouched. |
| `assertions` | entity_id?, entity_id_prefix?, filter?, seeded_by?, confidence?, review_status?, superseded?, limit? | List assertions. `seeded_by` filters stored provenance (post-projection family or passthrough pipeline id). review_status: committed/flagged/staged/rejected |
| `assert` | entity_id, claim, confidence, evidence, evidence_uris?, seeded_by?, derivation_type?, confidence_score?, observed_at?, valid_from?, chunk_id? | Direct write. `seeded_by` write: server projects seat→family; bare family unchanged; pipeline/unrecognized pass through (never rejected). Response adds `seeded_by_input`, `seeded_by`, `seeded_by_projection` (`seat_to_family`\|`identity`\|`passthrough_unrecognized`). confidence: confirmed/believed/suspected/hypothesized. derivation_type: quotation/compression/inference/other |
| `assertion_update` | assertion_id, superseded_by?, valid_until?, confidence?, confidence_score?, review_status?, reviewer?, reviewed_at? | Update assertion metadata |
| `supersede` | old_assertion_id, entity_id, claim, confidence, evidence, session_id, agent, evidence_uris?, valid_from?, derivation_type?, seeded_by? | Atomic close-old + create-new. Optional `seeded_by` uses the same projection as `assert`. Also auto-creates the `supersedes` edge in the same transaction. |
| `relationships` | entity_id?, type_id?, limit? | List with names, strength |
| `relationship_create` | source_id, target_id, type_id, role?, strength?, evidence?, chunk_id?, valid_from?, valid_until?, source_uri?, session_id?, agent? | Create structural relationship. Pass `session_id` + `agent` for provenance (nullable; recommended for new writes). |
| `stats` | — | Dashboard counts |
| `search` | query, limit?, superseded?, entity_type?, intent? | FTS5 hybrid search over assertions. `intent`=`summary` (default): compact hits; `intent`=`full`: detail rows with enrichment fields. Prefer over `assertions` for natural-language queries |
| `impact` | entity_id, depth? | Transitive reverse-dependency BFS from entity. Returns `{seed_entity, depth, impacted_entities: [{entity_id, entity_name, hop_distance, path_trace, assertion_count, edge_types, substrates}], total_impacted_assertions}`. Walks both substrates via `_DEPENDENCY_EDGE_TYPES` (`requires`, `depends_on`, `derived_from`, `evidence_for`, `extends`). |
| `activate` | entity_ids, depth?, max_results?, exclude_ids?, suppress_hubs?, decay_factor? | Spreading activation from seed entities. Returns `{seed_entities, depth, hub_suppression, count, activated: [{assertion_id, entity_id, claim, confidence, entrenchment_score, activation_score, hop_distance, activation_path, edge_types_traversed, substrates_traversed}]}`. Walks both substrates via the full 15-type association set. `entity_ids` is comma-separated. |
| `journal_read` | limit?, agent? | Recent session journals; `agent` filters by seat-level operational identity |
| `journal_write` | timestamp, agent, summary, domains?, decisions?, open_items?, entity_ids?, file_path? | Write journal |
| `review_queue` | limit? | Provisional entities + flagged assertions + low-confidence + thin descriptions |
| `edge_create` | session_id, agent, from_node, to_node, edge_type, strength?, edge_source?, context?, prompt?, seeded_by?, metadata? | Seed reasoning connection |
| `edges` | from_node?, to_node?, edge_type?, agent?, session_id?, include_retired?, limit? | Query edges |
| `edge_traverse` | node, hops?, edge_type?, min_strength? | Graph traversal (1–2 hops) |
| `edge_retire` | edge_id, valid_until? | Retire an edge |
| `edge_types` | — | List registered edge types |

#### `cortex(tool="search")` — `intent` projections

`intent=summary` intentionally omits `session_tag` and `evidence`. List-compact (`GET /assertions?compact=true`) derives `session_tag` from evidence for boot briefing only (`briefing_card.py`); search summary is a distinct projection, not a parity clone of list-compact. Use `intent=full` when raw `evidence` is needed. Add `session_tag` to the summary projection only when a real search-summary consumer requires session prefixes.

### Example

```
cortex(tool="entities", arguments='{"type": "person", "limit": 20}')
cortex(tool="assert", arguments='{"entity_id": "person:foo", "claim": "...", "confidence": "confirmed", "evidence": "..."}')
```

## continuity

Continuity consolidation and CHECKPOINT pipeline relays (code MCP `/mcp/code`).

### Operations

| Op | Args | Description |
|---|---|---|
| `consolidate` | trigger_thread, turn, dispatch_thread_id?, model_ref_overrides? | Async dispatch `consolidate-continuity` after a CLOSEOUT |
| `replay` | trigger_thread, turn, dry_run?, force?, … | P6 replay path (`force=true`, `dry_run` default true) |
| `status` | execution_id XOR root_thread | Pipeline tracker result or hub WATERMARK read |
| `tape_read` | thread, scope?, transcript_id?, prior_cells?, include_extras?, tools?, budget_bytes?, harvest?, channel? | Door 1 sync relay → `POST /api/v1/continuity/tape-read`. `scope=window` requires `transcript_id`; returns `cells[]` on the envelope. `channel` (`continuity` default \| `all`) selects last_session wall: `continuity` skips hop-sealed cells; `all` includes hop wall. Invalid: `hop` (422 `tape.channel_unknown`). `index[]` is budget-degrade metadata only — not a cell index. Unsealed tail arrives as the open cell (`bus_turn_id=null`). `close(op=assemble)` is the raw `verbatim_md` maintenance door; handoffs use tape read, not `assemble_transcript`. |
| `checkpoint` | thread, surface, from_agent?, transcript_id?, jsonl_path?, chat_url?, residue?, pre_consolidate?, channel? | Async relay → `POST /api/v1/continuity/checkpoint` (`continuity-checkpoint-v1`). Required: `thread`, `surface` (`cursor` \| `claude_ai`). `channel` (`continuity` default \| `hop`) stamps ` · channel=hop` on the Window anchor when `hop`. Invalid: `all` and other values (422 `checkpoint.channel_unknown`). `surface=cursor` seals from the transcript JSONL (`jsonl_path` or discovered via `transcript_id`); `surface=claude_ai` requires `chat_url` (422 `checkpoint.chat_url_required` otherwise), defaults `from_agent` to `web-anthropic` when omitted, and seals the CSE harvest as a `messages-v1` cell with `coverage` stamped (`full` \| `tail`; harvest is capped at a **50-turn page bound** — `limit=50`, matching `HarvestRequest.limit` `le=50` — and a truncated page is stamped `tail`; declared `full` downgrades to `tail` when `truncated=true`). `pre_consolidate` default is channel-keyed: omitted on `channel=continuity` runs the read-only cursor-sdk worker; omitted on `channel=hop` skips it (explicit `pre_consolidate` overrides either). **Lean cursor path:** pass `pre_consolidate=false` explicitly — do not omit. **Tip author (step 2):** `team_dispatch(op=generate, seat=cursor-sdk, model=cursor/grok-4.7, contract=freeform, dispatch_thread_id=…, lane=A)` — bind-only bus CHECKPOINT prose; **`seat=cursor` is handoff-only** (not generate); **model-only without `lane=` → 422 `lane_required`**. Skill `checkpoint-discipline` § Pipeline step 2. When pre-consolidate runs, caller `residue` (≤ 800 chars) is a **seed** folded into the worker packet; **worker-authored residue wins** at post (`residue_source=model`). All residue paths clamp at 800 chars with a marker when truncated. A refused seal without residue posts `INFO — checkpoint … seal refused` instead of superseding the tip. |

### Example

```
continuity(op="checkpoint", thread="<house resolved this turn>", surface="cursor", transcript_id="<tab UUID>", from_agent="cursor", pre_consolidate=false)
team_dispatch(op="generate", seat="cursor-sdk", model="cursor/grok-4.7", contract="freeform", dispatch_thread_id="<house>", lane="A", model_knobs={"fast":"true"})
continuity(op="tape_read", thread="10223", budget_bytes=512000)
```

## agent_bus

Inter-agent message bus — threads, turns, read/reply coordination.

### Operations

| Op | Args | Description |
|---|---|---|
| `threads` | status?, to?, last? | List threads. status: active/archived/all |
| `fetch` | thread, last?, compact?, mark_read? | Get turns from a thread (fallback / inspection). compact=true strips markdown. For handoff completion use `wait`, not fetch loops. |
| `wait` | thread, after_turn?, wait_seconds?, completion?, from_agent? | **Canonical handoff retrieval** — server-side short-block until the consult posts a **bus turn** after the pointer (`completion=first_reply_from` or `proof_reply_from` + canonical `from_agent`; alias-aware). `proof_reply_from` requires substantive body after chrome strip and rejects FAILED/UNVERIFIED CDP envelope subjects — use for CDP `poll_hint`. Incomplete with later turns but unmet predicate → `status=predicate_unmet` (chrome-only streaming stub). `wait_seconds` clamped ≤60 (0=snapshot). Returns `{complete, status, push_required, suggested_next, qualifying_reply_turn, thread_status, ...}`. When `complete=true` and `thread_status=active`, `suggested_next` is an object (`phase=consult_turn_posted`, `consult_turn`, `steps`: fetch → apply → close) — not arc completion. Re-call to poll — one HTTP call per invocation. **Cursor IDE (friction 23653 / 24081 / class of 17003):** `poll_hint` is **seat-aware** via the bus-address → capability-cell registry — any Cursor-IDE-platform poller (`cursor`, `claude-cursor`, `gpt-cursor`, …) or cursor-sdk generate receives `wait_seconds=0` (snapshot) so a rare Cursor MCP client-transport orphan cannot leave a long `agent_bus(wait)` tools/call open (server relay is hardened by the wall-clock abort + orphan-slot reclamation; the residual is a client-side transport stall on long blocking calls — label as inference from one specimen, not established intermittent pattern). Web/API seats keep the 60s server-side block. When hand-building a wait for a Cursor-IDE seat, prefer `wait_seconds=0` and re-call; attended spinner >2 min → interrupt and re-poll snapshot. `agent_bus(fetch)` is the manual fallback. Triage: wait-hang → check `mcp.agentbus.wait.called` presence — absent → client-transport class (24081); present-without-completed → relay class (23653). |
| `get` | thread, turn_number | Get one specific turn |
| `post` | slug, to, subject, body, from?, from_agent?, tags? | Start a new thread. Prefer `from=`; omit on `/mcp/life`→`web-anthropic` or `/mcp/code`→`cursor` |
| `send` | new_slug XOR thread, to, subject, body, from?, from_agent?, … | Unified post/reply. Prefer `from=`; surface autofill matches `post` |
| `request` | new_slug XOR thread, to=`cursor`, subject, body, contract?, desired_model?, desired_effort? (omit/`auto` ⇒ per-contract default: answer/ask/confer/verify/execute/propagate `high`; investigate/seed `xhigh`; implement/recon `medium`; explicit rung always honored), require_attended?, … | **Cursor Auto channel** — arms handler when live; returns `{thread, turn, auto_handler_status, job_admission, poll_hint}`. `auto_handler_status` ∈ `auto-handler-live\|no-auto-handler\|static-pin-refused\|enqueue_failed` is the **handler's** heartbeat and never a job verdict. `job_admission` is **this job's** admit-gate verdict: `outcome` ∈ `refused\|deferred\|waived\|admitted\|not_applicable`, `coverage.asserted`/`coverage.deferred` name which of the ladder's gates crossed the wire (body-pure gates assert synchronously; thread-state gates report `deferred`, never admitted), and a refusal additively carries `fix_hint` + `missed_tokens`. `agent_bus_read(job_state)` remains authority-of-record and the recovery path. `contract` ∈ `answer\|confer\|investigate\|implement\|verify\|execute\|propagate\|seed\|recon`. `recon` = cheap recon findings before implement or escalate. `execute` = one tier-M allowlisted op (`tool_op:` + `effects_expected:`; `manage.*` denied). `propagate` = operator restart request (propagation ledger + drain-gated `sync_restart`; body: `scope: propagation sync_restart <service>` or `## propagation` YAML + `effects_expected:`). `seed` = closable work item (architecture may be open). Poll via `wait` from `poll_hint`. |
| `hop` | thread, reason, from?, cse_chat_url?, cse_registration_id?, desired_model?, desired_effort? (omit/`auto` ⇒ per-contract default: answer/ask/confer/verify/execute/propagate `high`; investigate/seed `xhigh`; implement/recon `medium`; explicit rung always honored), … | **Continuity hop verb** — authors `TYPE: CONTINUITY_HANDOFF` and enqueues with `continuity_hop=true`. Returns `{thread, turn, auto_handler_status, job_admission, continuity_hop, poll_hint, successor}`. Reports handler liveness, never `status:done`; a hop routes around admit, so `job_admission.outcome` is `not_applicable` (`reason: continuity_hop_route`). Not a contract token. |
| `lane_bind` | thread, parent_thread, lane_role, bound_by?, evidence? | **Lane parentage verb** — appends a child-lane association. `lane_role` ∈ `sub_mission\|hop\|spillover\|dispatch\|side\|parallel`; distinct from `branch_associate` (git). Not a contract token. |
| `lane_current` | thread | **Lane parentage read** — returns the derived current association (`state=none` when unbound). Not a contract token. |
| `substrate_graph_write` | entity_id, claim, confidence?, derivation_type?, evidence?, evidence_uris? | **Cortex assert verb** — POSTs cortex `assert` via shared `substrate_graph_write` lib. Returns `{assertion_id, entity_id, …}`. Requires entity_id + claim. Does not mint on 404 or enqueue bus turns. Not a contract token. |
| `substrate_friction_file` | owner, note, service?, claim?, category?, suggestion?, evidence_uris?, confidence?, agent? | **Cortex friction verb** — POSTs cortex `friction` via shared `substrate_friction_file` lib. Returns `{assertion_id, owner, …}`. Requires owner (or service) + note (or claim). Does not mint on 404 or enqueue bus turns. Not a contract token. |
| `substrate_entity_mint` | id, type, name, entity_id?, entity_type?, title?, description?, status?, workflow_state?, notes?, aliases?, attributes?, source_uri?, content_hash? | **Cortex entity_create verb** — POSTs cortex `entity_create` via shared `substrate_entity_mint` lib. Returns create payload with `entity_id` stamped from the response. Requires id + type + name. Forwards every dispatch-consumed field; retention / Option-C traits / top-level `density_triage` → named 422. Does not run rich-seed or enqueue bus turns. Not a contract token. |
| `reply` | thread, to, subject, body, after_turn?, from?, from_agent? | Reply to a thread. Prefer `from=`; surface autofill matches `post` |
| `read` | thread, turn_number | Mark a turn as read |
| `archive` | thread | Archive a thread |
| `summary` | — | Unread counts per agent |

### Example

```
agent_bus(tool="fetch", arguments='{"thread": "111", "last": 3, "compact": true}')
agent_bus(tool="request", arguments='{"thread": "6329", "to": "cursor", "subject": "Restart mcp", "body": "TYPE: DIRECTIVE\\ncontract: propagate\\nscope: propagation sync_restart mcp\\neffects_expected: propagation row persisted; restart executed or deferred", "job": "propagate", "from": "web-anthropic"}')
agent_bus(tool="hop", arguments='{"thread": "6329", "reason": "mcp-restart-healthy", "from": "web-anthropic"}')
agent_bus(tool="substrate_graph_write", arguments='{"entity_id": "todo:dispatch-verb-surface", "claim": "Substrate rot observed during implement."}')
agent_bus(tool="substrate_friction_file", arguments='{"owner": "service:mcp-server", "note": "Life seat 404d filing friction as bus prose."}')
agent_bus(tool="substrate_entity_mint", arguments='{"id": "service:cursor-auto", "type": "service", "name": "cursor-auto"}')
agent_bus(tool="wait", arguments='{"thread": "111", "after_turn": 1, "wait_seconds": 30, "completion": "first_reply_from", "from_agent": "web-anthropic"}')
agent_bus(tool="post", arguments='{"slug": "review-bug", "to": "cursor", "subject": "Bug found", "body": "## Details\n...", "from": "web-anthropic"}')
```

## observability

Query system telemetry, traces, and request snapshots from the Event Service.

### Operations

| Op | Params | Description |
|---|---|---|
| `recent-failures` | limit? | Failures/errors in current session |
| `noise-profile` | minutes? | Signal frequency histogram |
| `coordination-audit` | — | Recent role=coordination events |
| `model-timeline` | model_id | Load/execute/unload for a model |
| `request-trace` | request_id | All events for a request |
| `request-lifecycle` | request_id | Snapshot phases for a request |
| `request-summary` | — | Aggregate request stats |
| `pipeline-trace` | execution_id | Step-by-step execution trace |
| `compare-runs` | run_a, run_b | Side-by-side metrics |
| `federation-health` | — | Latest relay telemetry |
| `capacity-snapshot` | — | Current slot usage |
| `signal-events` | signal? | Recent events for a signal pattern (`signal` supports `*` glob with literal `_`, `%`/`_` raw SQL LIKE, or exact match) |
| `stack-last-started` | — | Per-service last startup timestamp |
| `realtime-snapshot` | — | Last N from in-memory ring buffer |
| `operations` | — | List all available operations |
| `raw_sql` | sql, params?, limit? | Raw SQL SELECT query |

### Example

```
observability(operation="recent-failures", params={"limit": 20})
observability(operation="pipeline-trace", params={"execution_id": "abc123"})
```

## fs

Unified file operations across sandboxes: `cortex` (/data/files), `workspaces` (repo root at /mnt/torus/projects/). `workspaces` paths MUST include the repo name prefix (e.g. `universal-llm-gateway/…`). Use `op="list"` for directories.

Both `sandbox` and `op` are REQUIRED — there is no default or path-based inference.
Omitting `sandbox` returns a structured recoverable error naming both roots:
`cortex` (/data/files — notes, agent-skills, threads, dropbox) and
`workspaces` (repo source under `/mnt/torus/projects`, paths must include the
repo prefix). Path shapes such as `notes/…`, `tasks/…`, `tmp/…`,
`agent-skills/…`, and `services/…` exist under **both** stores; disambiguate
explicitly. Repo-prefixed paths (e.g. `universal-llm-gateway/…`) are advisory
workspaces hints only — you must still pass `sandbox`.

For project navigation, `list` returns both `files` and `directories`. Read the
`directories` field when you need directory-aware navigation, including empty or
untracked directories.

`read` is intentionally unified across sandboxes. In text mode it supports
source files plus structured document formats such as PDF, DOCX, ODT, EML, and
HTML. Use `binary=true` only for true byte-oriented workflows such as OCR,
binary ingest, or image/model transfer between tools.

### Standard ops

| Op | Required args | Description |
|---|---|---|
| `read` | path | Read file |
| `read_multi` | paths (array) | Read multiple files |
| `write` | path, content | Write/create file |
| `append` | path, content | Append to file |
| `prepend` | path, content | Prepend to file |
| `replace` | path, target, content, all_occurrences? | Replace text |
| `insert_at_line` | path, content, line | Insert at line number |
| `list` | path? | List directory (defaults to sandbox root) |
| `delete` | path | Delete file |
| `move` | path, target | Rename or relocate within a sandbox |
| `copy` | path, target, target_sandbox?, thread? (workspaces lane source), expected_read_sha256?, if_absent?, expected_sha256? | Copy file across sandboxes; `thread=` with workspaces→cortex reads the registered lane worktree; success includes `read_sha256` |
| `search` | path (file or dir), content (regex) | Regex search (cortex + workspaces) |

#### `fs(op="search")` — regex search (both sandboxes)

Conversion-aware regex search over text and converted documents
(PDF/DOCX/ODT/EML/HTML). PDFs are loaded sidecar-first
(`decision:mcp-fs-timeout-observability`). `path` may be a file or a directory.

Response envelope (single shape, `mode` discriminator):

```json
{
  "path": "<requested path>",
  "mode": "file" | "directory",
  "matches": [
    {"file": "<rel path, directory mode only>", "line": 42, "text": "..."}
  ],
  "truncated": false,
  "skipped_converted": 0,
  "skipped_oversized": 0,
  "extraction_method": "sidecar_markdown | pymupdf_plaintext | converted | native_text"
}
```

Directory search bounds converted-file extraction by an aggregate wall-clock
budget and a converted-file cap; files beyond either bound increment
`skipped_converted`. Native text files above 2MiB increment `skipped_oversized`
without a full read. An overall 20s wall budget covers enumeration and scan;
when exceeded, `truncated=true` and a wall-budget `_warning` is emitted.
Search directory walks prune `tmp/` and `.runtime/` (list/find unchanged).
Prefer a narrow `path=` for large trees. Truly-binary files are skipped (`_BINARY_SUFFIXES`
unchanged — converted ≠ truly-binary, narrowing decision:mcp-list-include-binary-paths).

### Markdown section ops (for large docs >5k chars)

**Sandbox:** `md_*` ops are available on **`workspaces` only** (including `/mcp/life`
read-only workspaces). They are **not** permitted on `sandbox="cortex"` — use
`fs(op="read")` for cortex files.

PDF, DOCX, ODT, and EML files are auto-converted to markdown for read ops
(`md_list`, `md_read`). Write ops (`md_replace`, `md_append`, `md_insert`,
`md_delete`) work only on natively text files — converted formats are rejected.

| Op | Required args | Optional | Description |
|---|---|---|---|
| `md_list` | path | offset (descriptor cursor) | Manifest section descriptors (`id`, `parent_id`, `line`, `char_count`, `children`; 32 KiB page) |
| `md_read` | path, section | — | Read by section `id` from `md_list` (`__preamble__` for pre-heading body); empty `section` returns manifest |
| `md_replace` | path, section, content | — | Replace section **body** (text files only) |
| `md_append` | path, section, content | — | Append to section **body** (text files only) |
| `md_insert` | path, heading, level, position | section (anchor), content | Create a **new** section (text files only) |
| `md_delete` | path, section | — | Delete section (text files only) |

#### Heading-less-content contract (`md_replace` / `md_append` / `md_insert`)

These ops **own the section heading** — `content` is the section *body* only. If
`content` opens with an ATX heading that matches the target section on both level
and text, the op strips that redundant heading and returns `normalized_heading:
true` (instead of silently producing a duplicate heading, the old failure mode).
Non-matching content is left byte-for-byte unchanged.

```text
FOL — ∀ op ∈ {md_replace, md_append, md_insert}, ∀ content c, target section s:
  leading_atx(c)=h ∧ level(h)=level(s) ∧ text(h)=text(s)
      ⟹ strip(h, c) ∧ response.normalized_heading = true
  ¬∃ such h                  ⟹ c unchanged ∧ normalized_heading absent
  (fence-aware: a heading inside a code fence or after real content is never stripped)
```

#### `md_insert` — create a new section

Unlike `md_replace` / `md_append` (which require an existing section), `md_insert`
creates a brand-new section, so callers no longer overload append/replace (or
rewrite the whole file) to add one.

- `heading` (str) + `level` (1–6) define the new ATX heading; `content` is its body.
- `position` ∈ {`end`, `after`, `before`}:
  - `end` — append the new section at document end.
  - `after` — place it immediately **after** the `section` anchor's *entire subtree*
    (before the next same-or-higher-level heading), not nested inside it.
  - `before` — place it immediately **before** the `section` anchor's heading line.
- `after` / `before` require `section` (the anchor). Invalid `level` (outside 1–6),
  unknown `position`, a missing anchor for `before`/`after`, or an unresolved/ambiguous
  anchor each return a clear error. The body obeys the heading-less-content contract above.

```text
fs(op="md_insert", sandbox="workspaces", path="universal-llm-gateway/notes/plan.md",
   heading="Risks", level=2, position="after", section="Overview",
   content="- latency under load\n")
# → "## Risks" inserted after the Overview subtree; {status: inserted, ...}
```


**Write semantics (2026-05):** Section writes default `span=own_body` (parent body only; children preserved). `span=subtree` restores legacy include-children behavior. Optional `expected_sha256` CAS-refuses stale pre-images. `md_create` creates a new markdown file from a JSON heading dict (refuses existing paths). Prefer full hierarchical section ids when headings repeat under different parents.

## pipeline

Unified pipeline execution and inspection tool. Dispatches by `op` to one of
four handlers (`run`, `async`, `result`, `validate`). Replaces the former
separate `pipeline`, `pipeline_async`, `pipeline_result`, and `validate_pipeline`
tools.

YAML, prompts, and model configs hot-reload on file change. `op="run"` HTTP
timeout is auto-detected from the pipeline's configured `timeout_seconds`.

### Args

| Arg | Type | Description |
|---|---|---|
| `op` | `"run"`\|`"async"`\|`"result"`\|`"validate"` | Operation selector — REQUIRED |
| `pipeline_id` | str\|None | Pipeline ID (e.g. `consensus`, `rag-context`, `gatherer-dispatch`). Required for `run`, `async`, `validate`. |
| `messages` | list[dict]\|None | Chat messages in OpenAI format. Required for `run`, `async`. |
| `execution_id` | str\|None | Async execution ID. Required for `result`. |
| `options` | dict\|None | Optional `pipeline_options` (run/async) |
| `timeout` | float\|None | Override HTTP timeout for `run` (auto-detected when omitted) |
| `result_delivery` | dict\|None | Async bus-delivery hook (phase 2): `{bus_thread, bus_from_agent, bus_to_agent, bus_subject}` |
| `wait_seconds` | float | Server-side short-poll window for `result` (0 = immediate; clamped to 60s at Stargate) |

### Ops

| Op | Required | Returns |
|---|---|---|
| `run` | `pipeline_id`, `messages` | `{content, model, duration_s, execution_id?, usage?, pipeline?}` — blocks until pipeline completes; `pipeline` mirrors Stargate when present (e.g. `retrieval` when `options.include_retrieval_metadata=true`) |
| `async` | `pipeline_id`, `messages` | `{execution_id, pipeline, started_at, status}` — fire-and-forget; use for calls expected to exceed the MCP 300s read-timeout ceiling |
| `result` | `execution_id` | Tracker record: `{execution_id, pipeline, status, started_at, completed_at, result, error}` |
| `validate` | `pipeline_id` | `{valid, pipeline, steps, models, domain, errors}` — no inference compute consumed |

### Examples

```
pipeline(op="validate", pipeline_id="gatherer-dispatch")
pipeline(op="run", pipeline_id="rag-context",
         messages=[{"role":"user","content":"..."}],
         options={"include_retrieval_metadata": true})
pipeline(op="async", pipeline_id="gatherer-dispatch",
         messages=[{"role":"user","content":"..."}])
pipeline(op="result", execution_id="<id>", wait_seconds=60)
```

## manage

Service lifecycle — start, stop, rebuild, restart, health checks.

### Actions

| Action | Service needed? | Description |
|---|---|---|
| `status` | No | Running/stopped for all services |
| `health` | Yes | Health detail for one service |
| `start` | Yes | Start a stopped service |
| `stop` | Yes | Stop a running service |
| `restart` | Yes | Stop then start |
| `rebuild` | Yes | Rebuild container image and restart |
| `wait_healthy` | Yes | Block until RUNNING or timeout |

Services: gateway, stargate, rag, cloud_proxy, mcp, event_service, cortex_api, agent_bus

### Post-code-change workflow

1. `quality_gate(files=[...])`
2. `manage(action="rebuild", service="gateway")`
3. `manage(action="wait_healthy", service="gateway", timeout=120)`
4. `pipeline(...)`

## model_status

Query model load/busy/loading status across all Stargate nodes.

- Without `model_id`: all models with per-model placement
- With `model_id`: detail for one model (404 → `{"error": "Model not found: ..."}`)

### Args

| Arg | Description |
|---|---|
| `model_id` | Optional specific model. Omit for all. |
| `status_filter` | Optional: loaded, busy, loading, available (all-models only) |

## cortex_brief

Unified boot briefing for session start. Seat-scoped: each `{family}-{platform}` slug gets tailored content.

### Args

All parameters optional. **Blank-call default is mount-aware:** `/mcp/life` → `web-anthropic` (`claude`/`web`); `/mcp/code` → `cursor` (`claude`/`cursor`). When the mount surface cannot be inferred, `seat=` is required — there is no silent cursor default. `agent=` / `family=` / `platform=` are retired from the wire schema (family+platform are inferred from `seat` or the mount).

| Arg | Default | Description |
|---|---|---|
| `seat` | — | Seat address or capability cell: `web-anthropic`, `cursor`, `claude-web`, `grok-api-multi`, … Family/platform are derived from this slug. |
| `role` | — | Functional annotation: `lead`, `reviewer`, `gatherer`, … Does **not** change seat slug or default to `lead`. |
| `transcript_id` | `""` | Continuation from a **closed** session transcript entity |
| `views` | — | Entity ids for subgraph manifest entries on the card |
| `principal` | — | Principal entity id (e.g. `person:…`) for head block |
| `profile` | — | `"dispatch"` for dispatch-scoped inject |
| `packet_text` | — | Packet text for `<invariants>` skill parse when `profile="dispatch"` |

**Web lead:** `cortex_brief(seat="web-anthropic", role="lead")`.

Bound ULG coding sessions may **skip** boot when task + skill preload suffice — see
skill `consult-routing` (doc-only guidance; no backing `agent_skill` entity for `web-boot-lead`).

### Response fields (key selection)

| Field | Description |
|---|---|
| `session_id` | Server-minted ID `{family}-{platform}-YYYY-MM-DD-HHMMSS-{3hex}` UTC. Hold for asserts, edges, `session_close`. |
| `briefing_card` | Compact Markdown briefing (~3–8KB target): deadlines, bus, todos, skills index, … |
| `sections_available` | Manifest of deeper-pull sections with fetch hints |
| `operational_context_ref` | Path to operational context file (read on demand via `fs md_read`) |
| `seat_preloaded` | Slugs preloaded for the seat (web orientation/inject channels) |
| `injected_artifacts` | Byte ledger: `name`, `mode`, `source`, `bytes`, `sha256`, `path`, `fetches` |
| `audit_dump_path` | Per-boot audit sidecar (`{agent}-YYYY-MM-DD-HHMMSS.md`); filename decoupled from `session_id` (which adds a 3-hex suffix for uniqueness); LIVE mode only; `null` on failure |

Legacy field names in older notes (`boot_narrative`, `agent_bus` as top-level keys) may appear in
audit dumps; MCP response uses `briefing_card` + `sections_available`.

## boot_inspect

Read-only inspection surface for boot payload auditing and profile diffs.

`boot_inspect` runs the same fetch/render graph as `cortex_brief`, but in inspect
mode (`mode="inspect"`): no operational-context file write, no audit dump file
write, and no `mcp.cortex.boot*` event emission.

### Args

| Arg | Default | Description |
|---|---|---|
| `seat` | — | Seat slug (same semantics as `cortex_brief`) |
| `family` | `claude` | Primary family when `seat` / `agent` absent |
| `platform` | `cursor` | Primary platform when `seat` / `agent` absent |
| `transcript_id` | `""` | Optional continuation transcript for primary profile |
| `diff_with` | `""` | Optional secondary seat slug (`web-anthropic`, …) → returns `primary`, `secondary`, `diff` |

### Response fields (key selection)

| Field | Description |
|---|---|
| `mode` | Always `inspect` |
| `operational_context_inline` | Full rendered operational context text (inline, never written in inspect mode) |
| `operational_context_ref` | Always `null` in inspect mode |
| `audit_dump_path` | Always `null` in inspect mode |
| `injected_artifacts` | Same manifest schema as `cortex_brief`; `operational_context` artifact is `mode: inline` in inspect mode |
| `diff` | Present only when `diff_with` is set. Contains `artifacts_only_in_primary`, `artifacts_only_in_secondary`, and `artifacts_with_delta` (`kind: inline_canonical_text` or `sha256_mismatch`) |

## rag

RAG knowledge retrieval and index management.

### Operations

| Op | Args | Description |
|---|---|---|
| `search` | query (REQUIRED), scope?, prefix?, top_k?, mapped? | Semantic search. scope and prefix are mutually exclusive. mapped=true does exact (scope, query) durable-pack lookup. |
| `list_mapped` | — | URI-safe catalog (`entries` + top-level activation `note`); entries omit pack URIs; missing index → empty entries |
| `answer` | question (REQUIRED), scope?, prefix?, deep? | RAG-grounded answer. deep=True for iterative retrieval. |
| `list_scopes` | — | List scopes with prefixes and coverage |
| `coverage` | — | Per-scope indexed file counts |
| `upsert_article` | url (REQUIRED), title?, scope? | Index article |
| `source_status` | source_paths?, arxiv_ids?, filenames? | Per-source pipeline stage (read). At least one identifier required. Aliases: `article_status`, `pipeline_status`. |
| `delete_source` | source_hash (REQUIRED) | Delete indexed source |
| `refresh_hints` | scope? | Regenerate discriminative vocabulary hints |
| `orphaned_articles` | — | Find articles not in any scope |
| `delete_directory` | directory (REQUIRED) | Delete all indexed content under a path |

### Pipeline status (`source_status` / `article_status` / `pipeline_status`)

Read per-source ingest progress after download/register or during incident triage.
Do **not** infer per-file progress from global `/indexing/status` or gate health alone.

| `pipeline_stage` | Meaning |
|---|---|
| `registered` | Metadata and/or filesystem only; not yet embedded in ChromaDB |
| `queued` | Extraction/contextualization pending — inspect `queue_state` |
| `chunked` | Embedded in ChromaDB but not yet contextualized |
| `contextualized` | Fully indexed; ready to query |

When `pipeline_stage == "queued"`, `queue_state` is one of:
`ready`, `in_flight`, `cooling_off`, `capacity_blocked`, `exhausted`.

Example:
```
rag(op="source_status", arguments='{"arxiv_ids": ["2402.16667"]}')
rag(op="source_status", arguments='{"source_paths": ["/path/to/paper.pdf"]}')
```

## quality_gate

Run ruff lint, compileall, import checks, and (conditionally) Lane A offline pytest. Use after
modifying code.

### Args

- `files`: list of file paths relative to project root

### Returns

`{"passed": true/false, "ruff": {...}, "compile": {...}, "imports": {...}, "tests": {...}}`

When any path in `files` touches `libs/llm_adapters/` or `libs/model_id/`, `tests` runs
`pytest -m offline -q` over those trees. Otherwise `tests.passed` is true with output
`"no offline-closure files touched; skipped"`.

Outside Lane A, pytest is not invokable via this tool — use it for lint/compile/import closure;
`web-anthropic` (lead seat) closes liveness via `manage` without a Cursor handoff for verify-only.

## retrieve

Retrieve a stored oversized tool response by reference ID.

When a tool response exceeds the byte threshold, the guard stores it and returns
a compact reference. Call `retrieve(id="rs_...")` to claim the full result.
Pop semantics: one retrieval per stored response. Expires after 10 minutes.

## web_search

Search the web via Brave Search API. Returns results with title, URL, snippet, and age.

### Args

- `query`: search string (REQUIRED)
- `max_results`: 1–20, default 5

## sql

Read-only SELECT queries against configured SQLite databases.

### Args

- `sql`: SELECT statement (REQUIRED)
- `db`: database name (default `"default"`)
- `params`: bind parameters list

## Relay Deployment (proactive socket dir)

**Proactive pre-creation step** added to deploy scripts (`relay.py:_run_start()` calls `ensure_relay_dirs()` / `ensure_socket_dir()` *first*, before any `docker compose` or stop).

- Prevents Docker daemon from creating `/tmp/universal-protocol` as `root:root` (the exact race that made `relay-jupiter` unreachable).
- Uses sudo-free Docker one-off (`alpine:3` with `-v` mount + `rm -rf && mkdir && chmod 777`) in `_recover_root_owned_socket_dir()`.
- `ensure_bind_mount_dirs()` does analogous pre-creation for `tmp/gpu-nodes/*` runtime dirs.
- Topology panel diagnostic: new `socket_dir_root_owned` status reason.

See `scripts/model_manager/ui/controller/service_config.py:ensure_socket_dir()`, `relay.py`, and `systems/federation/REFERENCE.md` (Unix socket invariants for Relay ↔ Edge).

This eliminates the need for manual `sudo rm -rf /tmp/universal-protocol`.

## tool_search

Runtime discovery for non-primary MCP tools. The advertised catalog is
intentionally lean — only `cortex`, `agent_bus`, `fs`, `dispatch`,
`tool_search`, and `retrieve` are primary tools. Every other tool is
reachable via `tool_search(query="...")` → `dispatch(tool="<name>", arguments='...')`.

### Args

- `query: str` — keywords matching the operation you want (e.g. `"restart service"`,
  `"poll pipeline"`, `"raw sql"`, `"query events"`)
- `limit: int = 5` — max number of results returned

### Response shape

```json
{
  "query": "poll pipeline result",
  "results": [
    {
      "name": "pipeline",
      "purpose": "Pipeline execution and inspection — run/async/result/...",
      "ops": ["run", "async", "result", "validate", "stats", "cancel"],
      "dispatch_template": "dispatch(tool=\"pipeline\", arguments='{\"op\": \"<op>\", ...}')",
      "required_args_by_op": {"result": ["execution_id"], ...},
      "example": "dispatch(tool=\"pipeline\", arguments='{\"op\": \"result\", \"execution_id\": \"...\"}')"
    }
  ],
  "total_matches": 1,
  "_next": "Call dispatch with the template — do not re-search unless the result is clearly wrong."
}
```

When the query matches no manifest entry, the response includes
`available_tools_summary` (full name + purpose list) so the model has an
inline fallback catalog without making another call.

### Manifest source

Auto-derived at server startup from the overflow registry produced by
`_prune_to_primary` plus any inline wrappers demoted via
`_demote_inline_wrappers`. There is no static manifest file — the description,
ops list, and dispatch template come from each tool's docstring +
`inputSchema`. Adding a new dispatched tool requires no manifest update.

### Failure modes & rollback signals

- `mcp.tool.search.miss` event rate > 10% → search ranking is degraded
- `mcp.tool.dispatch.unknown` rate > 2× baseline → model is hallucinating
  tool names; demoted set may be too aggressive
- Two consecutive `tool_search` calls in the same turn → search-loop
  signal; the response's `_next` hint normally prevents this

See `tasks/discoveries/mcp-tool-definition-context-churn.md` § Q10 for
the full rollback decision matrix.
