---
name: dispatch-shape
description: "On any cortex, agent_bus, dispatch, or rag MCP call \u2014 wire shape for tool/arguments JSON string, poll_hint, and handoff copy."
---

# Dispatch Shape

**Trigger:** On any `cortex`, `agent_bus`, `dispatch`, or `rag` MCP call, or when copying `poll_hint` after `team_dispatch(op=handoff)` (code surface only — see Surface gate).

## Surface gate (life vs code)

Life MCP excludes **CODE_EXTRA** (code primaries absent from `/mcp/life` — derived,
not hand-enumerated). Wire-shape rules for `cortex`, `agent_bus`, `dispatch`, and
`rag` run on every seat. CODE_EXTRA call sites = **code MCP only**. On life/claude.ai:
(1) run in-seat cognitive legs; (2) `agent_bus` ask a code seat to fire transport;
or (3) use `agent_bus(wait)` only — ¬ call CODE_EXTRA from life. Full gate +
IF6 CLI / `cse_session(followup)` posture: skill `consult-routing` § Surface gate.
cortex writes (entities, assertions, notes, skill ingest) are live ops, not lane B — see cortex-orientation.

## Wire invariant

Dispatch-style tools use two levels:

| Level | Field | Type |
|---|---|---|
| Outer | `tool` | string op name |
| Outer | `arguments` | **JSON string**, not object |

`arguments: string` prevents Anthropic web/Cursor from dropping optional object params. The wire form is intentional; do not “fix” it to object.

`response._next = advisory_affordance ∧ ¬authority`; the active contract (zero-mutation consult, propose-only, or packet `<output_format>`) overrides. Never let `_next` trigger a write the contract forbids.

## Right shape

```python
# wrong
agent_bus(tool="wait", arguments={"thread":"1271","after_turn":1})

# right
cortex(tool="entity_get", arguments='{"entity_id":"decision:foo","intent":"card"}')
agent_bus(tool="fetch", arguments='{"thread":"1271","last":3,"compact":true}')
```

Cursor `CallMcpTool`: outer `arguments` is an object; only the inner `arguments` value is a string.

Prefer `poll_hint.arguments_json` from the dispatch response — it is seat-aware
(Cursor-IDE seats get `wait_seconds=0` snapshot; web/API keep 60). Hand-building
a wait for a Cursor-IDE seat: use `wait_seconds=0` and re-call (friction 24081).

```python
CallMcpTool(server="vortex-code", toolName="agent_bus", arguments={
  "tool":"wait",
  "arguments":"{\"thread\":\"1271\",\"after_turn\":1,\"wait_seconds\":0}"
})
```

Common mistakes:

| Mistake | Fix |
|---|---|
| `arguments={...}` object | `arguments='{...}'` string |
| Paste `poll_hint.arguments` | Use `poll_hint.arguments_json` |
| Flatten op keys (`thread=`, `from_agent=`) | Put keys inside JSON string |

## Handoff poll hints

**Code surface only** — `team_dispatch`/`pipeline` are not on life MCP; on life, delegate handoff dispatch to a code seat and poll with `agent_bus(wait)` only.

`team_dispatch(op=handoff)` returns `poll_hint.tool`, human-readable `poll_hint.arguments`, and MCP-ready `poll_hint.arguments_json`.

```python
agent_bus(tool=poll_hint.tool, arguments=poll_hint.arguments_json)
```

Re-call until `complete=true`. Do not use `pipeline(op="result")` (code surface only); handoff has no `execution_id`.

Polling `from_agent`: on-behalf delivery posts under the **role seat label**, not model name. Use top-level `reply_from_agent` from admit response in `wait(from_agent=...)`; do not infer from `resolved_model`.

## Large payloads

`arguments must be a JSON-encoded object string` on quote-heavy payloads usually means escaping failure, not schema drift.

Do not hand-escape large `transcript_md`, `handoff_prompt`, code fences, or quoted JSON into the string. Move payload off the JSON-string channel:

- Write a file and pass server-read path/ref params (`transcript_jsonl_path`, `handoff_source_path`, `source_ref`).
- For **dispatch bind/harvest** over Cursor JSONL: call `cortex(assemble_transcript, jsonl_path=<uuid>/<uuid>.jsonl, …)` and read `transcript_md` — do not Read raw JSONL (tool payloads bloat tokens). Harness injects this on every cursor-sdk dispatch.
- On Cursor, use `/agent-bus` / `scripts/agent-bus` direct UDS for fetch/reply/wait or quote-heavy bodies.

Applies uniformly to `cortex`, `agent_bus`, `dispatch`, and `rag`.

## team_dispatch op reference (tools/list depth)

Moved out of the MCP `team_dispatch` tools/list description (shape-c trim). Calling
contract (ops list, required shapes, handleable errors) stays on the tool; this
section holds per-op narrative.

### claim / registry / ledger

- **claim:** `work_key` + `thread`. Holder is `caller_agent`. Optional `seat_name`,
  `address`, `work_status`. 409 `WORK_KEY_HELD`. 422 `INVALID_WORK_KEY`,
  `INVALID_TTL`, `ADDRESS_UNREACHABLE_SHAPE`.
- **claim_release:** `claim_id` + `outcome`∈{completed,failed,withdrawn}. 404/409/422
  as on the tool. cursor-sdk stdio bridge may inject `claim_id` /
  `caller_agent` from env — hub never reads that env.
- **claim_update:** patch `work_status` / `address_patch` / `note`;
  `landed|abandoned` releases. Same bridge injection.
- **occupancy:** `work_key` → occupancy, not progress.
- **registry:** optional `state` (live|all), `window_hours`, `work_key_prefix`.
  ≤5120 UTF-8 (`truncated` when trimmed). Read
  `team_dispatch(op=registry, work_key_prefix=<key>)` before acting on a work_key;
  `op=generate` auto-records the dispatch row.
- **ledger:** `work_key` + optional `limit`/`window_hours` under 5120 UTF-8.

### generate / to_thread / steer / handoff

- **Global:** MCP `contract` → Stargate body `job`; `purpose` → body `purpose` on
  generate only. `messages[]` is not a param; `transcript_id` is provenance-only.
- **generate:** `contract`∈ admitted GENERATE jobs. On `seat=cursor-sdk`, omit
  `wake_lane` and do not pass `reasoning_effort`. Code review:
  `contract=code-review`, `model` from `impresario.critic` (default `cdp/opus-5.5`),
  `reasoning_effort=high`, omit `purpose`/`role`. Delivery review uses
  `contract=delivery-review`. `contract=implement`/`wrap`/`sketch`/`conductor` are
  materializer paths (`source_ref`, no inline prompt). Lane B only for top-level
  cursor-sdk; Lane A → `CURSOR_LANE_A_REFUSED`. Write-class lane-B code dispatches
  carry `arch_context:` → `document:ulg-architecture-context`.
- **to_thread:** `contract`∈ admitted TO_THREAD jobs; `thread` required.
- **steer:** GIW 404/409/422/503 fail-closed. `inject`→202.
  `park_for_restart` keeps `execution_id` until resume CLOSEOUT.
  503 `GIT_WORKER_DRAINING` = refused not queued.
- **handoff:** `seat`∈{web-anthropic,cursor}. `packet_path` repo-relative (strip
  leading `universal-llm-gateway/`). `source_ref` grammar on the tool; bare path →
  `source_ref_unparseable`.

### cursor-sdk 422 / tool surface

Also: `nest_under_sdk_only`, `CURSOR_NEST_DEPTH_EXCEEDED`, `resume_of_sdk_only`,
`lane_sdk_only`, `CURSOR_LANE_B_WORKTREE_MISSING`, `workspace_sdk_only`, skills
422s (`skills_cursor_unresolvable` | `skills_mcp_predicated` |
`cdp_skills_path_sim_rejected`). `force=true` skips Gates 2–4 only.
`mcp`/`server_tools` None = defaults; False = suppress. `knob_resolution` reports
reasoning knob outcome on `model=cursor/…` admits.

Related cursor_only depth (fs-read, not MCP-skills-delivered): `dispatch-workflow`,
`consult-routing`, `work-item-seed-path`, `path-sim`, `claude-ai-cdp-navigation`,
`operator-proxy-substrate`. Also `agent_skill:cdp-operator-proxy`,
`agent_skill:directive-authoring-standard`, `agent_skill:consult-posture`.
