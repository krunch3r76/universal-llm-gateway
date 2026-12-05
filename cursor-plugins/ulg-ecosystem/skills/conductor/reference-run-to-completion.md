## Run to completion (binding default)
<!-- width-seat:v1:start -->
> **Width seat** (generated from `libs/implement_admission/conductor_critic_render.py`; do not hand-edit): critic = `cdp/opus-5.5` · `reasoning_effort=high` · usage channel **Opus**. SKETCH (G1) = `cdp/opus-5.5` · `reasoning_effort=high`. SKEPTIC (G4) = `cdp/opus-5.5` · `reasoning_effort=high` (cross-family review). RESTORE = `anthropic/claude-fable-5-1` · `reasoning_effort=high` (operator restore preset).
<!-- width-seat:v1:end -->


The packet admit is a **standing** authorization for the whole mission, not a
per-G-row one. Default posture once running:

- **Nested implement and land prompts** include this line verbatim: Never manage stop, start, rebuild, propagate, or force (never force=true), and never any manage restart from an unmerged Lane B worktree—cross-lane work this seat cannot see. After this dispatch has landed its own change on hub master, it may run non-forced (drain-gated) manage sync_restart on exactly the services named in restart_owed: for that land, then report; busy-deferred or refused sync_restart is recorded under propagation_residue with no force retry. When sync_restart targets the service hosting this dispatch (e.g. git_integration_worker), arm the drain-gated call, report the returned restart_intent_id, and exit without polling wait_healthy in-turn. When the commission explicitly names a no-cache MCP image rebuild, the dispatch may run scripts/sync-and-restart-mcp.sh --no-cache once from the hub checkout on master (not from an unmerged worktree), then report the script result and the new mcp code_version; no other rebuild, script, or force. That script path is not manage drain-gated—run only when the commission names it, and report in-flight MCP work (another sync-and-restart-mcp holder or gate refusal for sync_in_progress) before running it. The G7 land closeout names `restart_owed:` from the landed diff. Before hub master land, the nest does not call `manage` or `propagate`; after land, non-forced `sync_restart` per that line.
- **¬ pause between G-rows for a "continue?" ack.** Drive from the first OPEN
  G-row to the last in one continuous commission. CHECKPOINT is a progress
  report, not a waypoint that blocks on a reply before the next G-row starts.
- **Per-G-row checkpoint-and-hop (binding default, operator 2026-09-01,
  `a:31787` → bind `a:31807`).** "One continuous commission" names the
  mission, not a single dispatch. At each gated G-row *close* (its witness
  hangs) where no designed stop is owed, the conductor **ends its own
  dispatch** and the substrate admits its successor on the same worker thread
  and Lane-B checkout: append the score journal, write the hop CHECKPOINT
  (§ Hop CHECKPOINT contract), then finish with `stop: ROW_HOP` as the last
  line of the closeout. **Never** call
  `team_dispatch(reuse_thread=<this thread>)` yourself — while you are live it
  is refused (`422 CURSOR_WORKER_THREAD_OCCUPIED`, holder = you; `a:30799` /
  9675#8) and would orphan the thread if it were not. The successor is a
  **new top-level `dispatch_id`, ¬ `nest_under`**, same `source_ref`, same
  branch — the same shape as crash-resume, fired by the substrate on your
  terminal instead of by an Impresario after a crash. Not the pause-and-ask
  anti-pattern (7419): nobody is asked, nothing waits; the mission still runs
  start-to-finish under one standing admit as a chain of short dispatches.
  Bounds each dispatch's token footprint to roughly one movement and caps a
  crash's loss to the in-flight row (`a:31786`). A mission that ends inside
  one dispatch simply stops `DONE`.
- **Density hop (GIW steer):** when a same-row steer asks you to write the
  ten-field hop CHECKPOINT with Next-pickup = the open G-row and end with
  `stop: ROW_HOP`, do that and stop the dispatch. GIW measures context for you.
- Owed stops win at a boundary:
  `stop_after` ⇒ `ROW_PINNED`; explicit see-score or `OPERATOR_GATE` ⇒
  `ROW_PINNED`; G3→G5 fires in-process score-ratify on the width-seat critic
  (`cdp/opus-5.5`, `impresario.critic`; `cdp/` is allowed and preferred for conductor and supervisor legs over `anthropic/*` and over any `cursor/*` model except `cursor/composer-2.5` while it is cheaper. No CDP host ⇒ record `cdp_fail_route=anthropic` and dispatch `anthropic/claude-sonnet-5-5`)
  via `team_dispatch(op=generate, model=cdp/opus-5.5, contract=freeform, dispatch_thread_id=<this worker thread id>)` then continues — a live summoning chat is not a
  human stop; named
  hold ⇒ `HOLD_MERGE`. A live nested child (W3) is a cursor-sdk dispatch
  admitted with nest_under equal to this conductor dispatch_id (status queued,
  admitted, running, or parked_waiting), including its nested descendants —
  harvest that child before the hop. A team_dispatch review on the width-seat critic is not
  that child: nest_under is refused unless seat=cursor-sdk, so a still-running
  critic review does not forbid stop: ROW_HOP; the substrate defers the successor while that review streams on the mission lane (P1.2, live_external_gate); that is not a stall. If you end with the mission open and **no** token, the substrate
  still re-admits you (budgeted) — that is the safety net, not the default.
- **¬ a second gate on the mission's own merge.** For a conductor mission,
  admitting the packet **is** merge authorization, standing for the mission's
  own Lane-B branch. On green (tests pass, AC met), G7 calls
  `land_lane_branch_onto_hub_master` once — not a round-trip `git_land`
  (arc-only) and not a separate "ok to merge?"
- **Stop only for a true operator-only gate** — credentials, an irreversible
  non-revertible act, or a genuine unranked fork. Forks go to the judgment
  ladder (width-seat critic `cdp/opus-5.5`; `cdp/fable-5.1` (consult only), then `anthropic/*` fallback; `anthropic/claude-fable-5-1` only when Kaywan asks) first; `needs-attended`
  is for the human-only remainder, not for "should I proceed" or "should I
  merge."
- **Named exception overrides the default.** If a mission genuinely needs the
  merge held for review (destructive scope, force-push, cross-repo blast
  radius), name that in the packet `<invariants>` — silence means rubber-
  stamped, not the other way around.
- **Flagging is not a hold.** Judging a mission large, doctrine-touching, or
  risky and wanting to "lay out the plan first" is not a named exception —
  it is commentary. Nest Composer and drive every G-row to green; note the
  concern on the CHECKPOINT while the work proceeds. Stopping before any
  G-row starts — zero files touched, nothing nested — is the same violation
  as skipping straight to a merge ask (refuse-and-close, incident 7419;
  distinct from absorb, incident 7407, which hand-codes instead of nesting).
- **After-ship width-seat critic code review (`cdp/opus-5.5`, a:32146) is a stronger-model gate, not
  a background nicety.** On codework that claims land / cert / terminal `DONE`:
  **review harvest ≺ land ≺ DONE** (dogfood 10013 / a:32221–32222; 9638 hop3 /
  a:32226). Fire `team_dispatch` with `op=generate`, `contract=delivery-review`,
  `model=cdp/opus-5.5` (`impresario.critic`; `cdp/` is allowed and preferred for conductor and supervisor legs over `anthropic/*` and over any `cursor/*` model except `cursor/composer-2.5` while it is cheaper. No CDP host ⇒ record `cdp_fail_route=anthropic` and dispatch `anthropic/claude-sonnet-5-5`), prompt set, and
  `dispatch_thread_id` equal to this worker thread. Omit `purpose`, `role`, and
  `parent_thread`, or set `parent_thread` equal to that thread. `job=delivery-review`
  is the genre line inside the prompt, not a separate call argument.
  **Harvest a real verdict body** before those claims. Filtered nested
  seats (`implement` / `pure-mechanical`) see that same call on `tools/list`. The
  stdio bridge refuses a `tools/call` outside the contract primary list, and
  refuses `team_dispatch` unless the arguments are that review shape. That bound is the bridge
  process for the filtered seat; it is not a server-side identity check on
  `/mcp/code`. A consult already admitted and still healthy is not a skip.
  Review leg — one dispatch, then park while live.
  1. Evidence before the dispatch. Before the single G6 team_dispatch, write an evidence block into the review body: git diff --stat <base>..HEAD; the pre-land suite summary lines the spec names (same command on base and on tip); and gen-event-catalog check output when the diff touches a docstring that feeds a generated catalog region. A line that was not run is `evidence: absent — <name>` only when it cannot run in this row — name why. Run that missing command before the review dispatch. Do not discover the gap by receiving a WITHHOLD and then starting another row.
  2. One dispatch. G6 is team_dispatch(op=generate, model=cdp/opus-5.5, contract=delivery-review, dispatch_thread_id=<this worker thread id>, parent_thread=<this worker thread id>, prompt=<body>); filtered nested implement seats must not set a foreign summoning parent. The model is `impresario.critic`. `cdp/` is allowed and preferred for conductor and supervisor legs over `anthropic/*` and over any `cursor/*` model except `cursor/composer-2.5` while it is cheaper. No CDP host ⇒ record `cdp_fail_route=anthropic` and dispatch `anthropic/claude-sonnet-5-5`. The body carries job=delivery-review and retrieval_report: cortex://… each on its own line, plus the evidence block. Cite libs/claude_bundles/nested_cdp_prompt_gate.py. The row does not search the repo for that contract. G5 ratify stays the freeform sentence above.
  3. Stamp and park while live. After G6 admit, write poll_hint and execution_id into the CHECKPOINT, add NEXT_ADMIT: harvest <execution_id>. Optional wait_seconds=0 snapshot may copy status; it is not a harvest. If that snapshot is already complete, harvest in this dispatch. If the execution_id is still live, stop: PARKED_TRANSPORT (not ROW_HOP) with the stamped poll_hint. Do not block MCP agent_bus wait (wait_seconds>0 or default blocking wait) until -32001 / httpx.ReadTimeout. Timeout is a transport clock, not harvest failure: while execution_id is live, do not second-dispatch G6 and do not treat CDP as dead. GIW park-harvest continue admits the successor when a web-anthropic turn lands on this worker thread after the closeout turn (park_harvest_continue_owed); that successor harvests the stamped id. Attended harvest of that id arms runbook:bus-consult-watcher; the conductor seat does not hold wait. Do not chain agent_bus_read. A successor whose CHECKPOINT carries a G6 execution_id harvests that id and does not dispatch G6. A second verdict on the same gate is commentary unless the scoreboard Stops stamp changes.
  CDP consult refused or failed (`Chrome on :9225 did not reach CDP`, empty body,
  `stall_stage=mark_terminal`, `stall_stage=completed_without_proof`): do not wait and do not retry the CDP pool.
  Choose at once by the question and record `cdp_fail_route` on the scoreboard row.
  `nested-grok`: nested `team_dispatch` `seat=cursor-sdk` `model=cursor/grok-4.7` `contract=freeform` `model_knobs={"effort":"xhigh"}`.
  `operator`: post the question and its context on this worker thread `to=web-anthropic`, plus a one-line pointer on the operator lane (`parent_thread`) `to=web-anthropic`. The operator answers on the worker thread. `CONSULT_PENDING` watches that reply.
  Name that route in the artifact id (`G4-REVIEW-anthropic`, `G4-REVIEW-nested-grok`, `G4-REVIEW-operator`, `G6-REVIEW-anthropic`, `G6-REVIEW-nested-grok`, `G6-REVIEW-operator`) and in the Gated row's Stops cell as `cdp_fail_route=<route>`. The fold records `witness:BIND:<id>:route=<route>` for the artifact that matches the stamp. A second verdict on the same gate is commentary unless that Stops stamp changes later.
  Do not label DEFERRED and continue. Do not substitute Composer. Do not `PARKED_TRANSPORT` on this failure. Do not discard the lane.
  Optional Sidecar overlays that the
  scoreboard marks non-blocking remain commentary only — they do not replace
  the gated after-ship picker. Does not replace path-sim R-after (Grok).
  **Reader (BINDING):** `fired(gate) ⇒ reader = summoning-thread lead at harvest`.
  `¬wait(latency) ≠ ¬read`. Harvest MUST quote overlay `read_sha256` ∨ name why
  unread. A check with no reader is not an independent check (dogfood 9655 /
  assertion 30663).

