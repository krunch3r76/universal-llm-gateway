---
name: hop
description: "Hop this Cursor seat to a successor session: export user-assistant turns, automatically wake_tab a rich CONTINUITY brief, rebind mailbox tip, and mint voice. Invoke when told to hop."
trigger_match_terms:
  - hop
  - ide-hop
  - hop now
  - Use the hop skill
related_skills:
  - ide-continuity
  - lean-dispatch
---

# Hop

Open a successor session on the same Glass host. Every hop exports dialogue, authors CONTINUITY from the departing seat's own state (no operator nudge), then mints the successor with automatic `wake_tab` delivery of that brief.

## Trigger

The operator says `hop`, `ide-hop`, or `hop now`, or a packet or hop message says `Use the hop skill`.

## Refuse

- Do not run `scripts/liaison-ide-hop.py`.
- Do not name, read, or point at a compaction segment file (`segment_*.md`, `compaction/INDEX.md`).
- Do not print a voice client secret.
- Do not hop without authored CONTINUITY fields: a non-empty **Completed** list, **Open / Where we left off** pointers, and the export **Share URI** in **Verified** (and in the brief body).
- Do not omit the automatic CONTINUITY `wake_tab`; do not wait for the operator to paste continuity text or nudge the successor to read handoff state.

## Web-semantics vision (cursor desk)

Standing posture **every hop session** on the Cursor desk — keep it in view before exports, CONTINUITY, and retrieval:

- **REST-grow over MCP-shrink:** grow typed HTTP on fleet services; method + path should state the action. MCP remains the client adapter — not a parallel catalog of opaque tool names when a read-only route already expresses intent (`cortex://notes/system/architecture/mcp-shrink-rest-grow-vision.md`).
- **Self-documenting endpoints:** e.g. `GET /hop-exports` (list) and `GET /hop-exports/latest` (newest row) — the URL/method is the vocabulary; list rows are filename-derived only, so `latest` is the safe pick before acting.
- **Desk vocabulary:** CONTINUITY, handoffs, and operator-facing prose use the same verbs the routes use (`list`, `latest`, `export`, `mailbox`, `local_api` relay) — not generic “call a tool” or “fetch JSON” when REST is the bound surface.
- **Successors:** pass this alignment in the brief; do not drift toward overflow MCP twins for capability already on cortex-api.

## Steps

1. **Export dialogue.** From the repo root, run `"$HOME/.venvs/universal/bin/python" scripts/molten-export-transcript.py <departing-session-id> --gui-host <gui_host> --mailbox <mailbox>` (default host `orion-node`; mailbox = house/mailbox thread id already in play — **digits only**, 1–18 chars, no stripping of invalid characters). The script uses Molten CDP `conversation.open` / `transcript`, keeps user/assistant dialogue only, and shell-writes `cortex://tmp/cursor-transcripts/{mailbox}-{unix_ts}-current_<id>.json` (unix seconds for ordering; exclusive create; no overwrite of an existing hop export). Parse the JSON stdout and keep the `"uri"` when `"ok"` is true (do not treat a bare path line as the handoff pointer). Do not use `scripts/cursor-export-messages.py` (retired) or point at a JSONL / compaction segment. Do not rename legacy unprefixed `current_<id>.json` files.
   Falsifier: a JSONL exporter was run, explorer Save As was used as the primary path, `"ok"` was false / `"uri"` missing, mailbox was non-digit or stripped and continued, or the write used the unprefixed `current_<id>.json` name when `--mailbox` was set.
   Specimen: `cortex://tmp/cursor-transcripts/25759-1700000000-current_d38c5d35-612b-49fd-a233-e52790f37d31.json`.

   **Retrieval (pass-two).** Seats without the mount can list or resolve the newest export via cortex-api: `dispatch(tool="local_api", arguments='{"service":"cortex-api","method":"GET","path":"/hop-exports/latest?mailbox=<digits>"}')` for the newest row, or `/hop-exports?mailbox=<digits>` for the full ascending list. On hosts with the repo import path, use `from cursor_bridge.hop_exports import list_hop_exports, latest_hop_export`. List rows come from filenames only and are not checked against file bodies — call `latest` (or the latest route) before acting on the newest export. A **409** on latest (`hop_exports_latest_tie` or `hop_exports_latest_mailbox_mismatch`) means stop and report `detail` to the mailbox owner; do not pick another row — it clears when the next hop is written. A **503** `hop_exports_dir_missing` goes to the operator (cortex files root / deploy). REST vs MCP shrink vision: `cortex://notes/system/architecture/mcp-shrink-rest-grow-vision.md`.

2. **Author CONTINUITY brief fields (mandatory — every hop, without operator prompt).** Before successor submit, the departing seat fills from its own session state everything `libs/cursor_bridge/molten_hop_continuity.py` → `build_hop_continuity_brief(...)` needs:
   - **mailbox** — digits only (house/lane thread in play).
   - **predecessor agent/session id** — this tab's departing UUID.
   - **Completed** — bullet list of what this predecessor finished (repeatable lines; not empty on a real hop).
   - **Open / Where we left off** — remaining work: todos, OPEN FORKS, sidecar `cortex://` URIs, next discussion item (repeatable; not empty when work remains).
   - **Verified** — at least the molten export URI and any `verify.ok` facts from this seat.
   - **Successor read instruction** — the successor must read the molten transcript on the Share URI (`cortex://tmp/cursor-transcripts/...`); must **not** read a compaction segment (`segment_*.md`, `compaction/INDEX.md`). The formatted brief ends with confirm + "Do not re-read a compaction segment."
   Falsifier: hop continued with empty **Completed** and empty **Open** lists, missing export URI in **Verified**, or continuity text deferred until the operator pasted it.
   Specimen (mailbox `25759`): brief opens `CONTINUITY from predecessor <uuid>.` / `Mailbox: 25759.` / `Where we left off:` / `Completed:` bullets / `Verified:` including `export cortex://tmp/cursor-transcripts/25759-…` / `Open / size-gate:` e.g. three OPEN FORKS + sketch sidecar URI / `Export: <uri>` / confirm line — same shape as `build_hop_continuity_brief` output.

3. **Mint successor + mailbox rebind + CONTINUITY wake (prefer one CLI).** After export and authored fields, run `scripts/molten-hop.py` from repo root (required for mailbox hops; default for all Molten hops). Pass the export and CONTINUITY inputs as flags so mint, `submit_hop_handoff` first user turn, voice mint, mailbox rebind, and CONTINUITY `wake_tab` run in order without a separate manual continuity step:

   `"$HOME/.venvs/universal/bin/python" scripts/molten-hop.py --export-uri <cortex://…> --predecessor-id <departing-uuid> --gui-host <gui_host> --mailbox <mailbox> --completed "<line>" [--completed …] --verified "<line>" [--verified …] --open-item "<line>" [--open-item …] [--title "…"]`

   The CLI builds the brief via `build_hop_continuity_brief`, calls `submit_hop_handoff` (handoff names the export URI and says a CONTINUITY brief follows), then `after_hop_successor` → `rebind_hop_mailbox_subscription` when `--mailbox` is set, then `send_hop_continuity_via_wake_tab` with the authored brief. Do **not** pass `--no-continuity` except dry-run/debug; it is not the hop protocol.

   **Substrate (when not using the CLI):** `submit_hop_handoff` + `bridges.voice.mint` only allocate and first-turn the successor; they do **not** replace CONTINUITY. You must still call `after_hop_successor` (or equivalent rebind + `send_hop_continuity_via_wake_tab`) with the **same authored brief** from step 2. `bridges.agents.createAgent` discards its `text`; the handoff lives in `sendMessage` — see substrate notes in prior hops (`ec73043d` / `be0a01fa` specimens).
   Falsifier: mailbox hop used only raw `createAgent` + `voice.mint` with no `molten-hop.py` or `after_hop_successor`; CONTINUITY never `wake_tab`'d; successor handoff pointed only at compaction or JSONL; `--no-continuity` on a production hop.
   Specimen: `molten-hop.py --mailbox 25759 --predecessor-id 142c8b63-… --export-uri cortex://tmp/cursor-transcripts/25759-1700000000-current_….json --completed "…" --verified "…" --open-item "…"` → JSON `post_successor.continuity` ok; subscription row on mailbox `25759` moves predecessor → successor before continuity fires.

   **CONTINUITY delivery dedupe (retry-safe).** `send_hop_continuity_via_wake_tab` probes the successor session via Molten `conversation.open` / transcript **before** Glass `sendMessage`. When a user row already matches this hop's brief (`CONTINUITY from predecessor <id>` plus `Mailbox: <digits>` when set), it returns `ok: true` with `skipped: true` / `reason: continuity_already_present` and does **not** call `relay_wake_tab` again. A failed or unreachable probe does **not** skip — mandatory first delivery still runs.
   Falsifier: a verify/retry path posts a second identical CONTINUITY user turn after the first landed (specimen: predecessor `b48377cd…`, successor `fe98c837…`, mailbox `25759`).

### CONTINUITY delivery edge cases

| Situation | Behavior |
|-----------|----------|
| First delivery; no matching user row | `relay_wake_tab` → `bridges.agents.sendMessage` with full brief |
| Retry/verify after brief visible in successor transcript | Skip send; `continuity_already_present` |
| Probe fails (`no_page`, CDP timeout, `conversation_open_rejected`) | Deliver anyway (do not treat as present) |
| Brief missing predecessor line | Needle parse partial; match on `CONTINUITY from predecessor` prefix only |
| Operator passes `--no-continuity` | No wake (debug only; not production hop) |

4. **Wake subscription lifecycle (binding — hop + review handoff).**

   **Hop definition (operator — a:45606):** A hop IS (1) unsubscribe the old tab from all wakes, (2) the successor tab subscribes. Unsubscribe-then-resubscribe is the hop, full stop. Any wake that still lands on the old tab after that pair (e.g. waiter/`agent_id` delivery of a closeout) is evidence the hop definition was not followed — not a separate procedure beside hop.

   Two wake kinds; both are part of the handoff lifecycle:
   1. **Hop / house tip wake** — mailbox or house `thread_scope` that arms the live seat.
   2. **Review closeout wake** — worker/coord thread for a Grok bot / `team_dispatch` review. The closeout **arrives as a wake**, not as a plain landed poll result the desk invents later.
   - **Departing seat ≺ hop:** unsubscribe this tab from **all** wakes it holds (tip and related closeout/lane threads). Do not leave the predecessor as a live hop tip.
   - **Mailbox rebind → successor:** when a mailbox / house thread is in play (e.g. `--mailbox 25759`), `molten-hop.py` / `after_hop_successor` / `rebind_hop_mailbox_subscription` performs agent-bus `subscribe` (`POST /endpoint-subscriptions`) with `agent=cursor`, `thread_scope=<mailbox>`, `surface=cursor`, `display=<gui_host>`, `agent_id=<successor>`, `bound_by=desk-hop` **after** successor mint and **before** CONTINUITY `wake_tab` (UDS endpoint — endpoint-first; see `rule:endpoint-data-access`). `AGENT_BUS_DB_PATH` must still be set in the environment for any library fallback.
   - **Successor on arrival:** subscribe to the hop/house wake(s) it will own (home mailbox/house + any live lane mailboxes named in CONTINUITY). Continuity wake targets the successor `agent_id`.
   - **Desk / current worker:** owns the **review closeout** wake. When firing a Grok bot / cursor-sdk review, the desk **subscribes to that review’s worker/closeout thread** as part of the dispatch workflow so the closeout wake delivers and is consumed. Hop seats do not steal desk review subscriptions; the desk keeps them across a hop unless the desk itself retires.
   - **Hop vs review wait:** hopping does not require the review to have finished — but the desk must already hold (or immediately take) the review closeout wake subscription so the result is not orphaned.
   Falsifier: hop leaves the predecessor as hop tip; successor never subscribes; review closeout has no desk wake subscription; desk treats review output as poll-only and never arms the closeout wake; CONTINUITY `wake_tab` fired before mailbox rebind on a mailbox hop; **any wake still delivers to the unsubscribed predecessor** (specimen: mailbox `25759` hop `c8af109c…` → `03d30e5f…`, worker `25773` CLOSEOUT via `agent_id` to the old tab — a:45606).
   Specimen: subscription `22842` replaced `22840` on mailbox `25759` (predecessor `142c8b63` → successor `97de7fae`); review harvest sub on worker `25761` (`bound_by=review-harvest`) for Grok naming review.

## Falsifier

The hop ran `scripts/liaison-ide-hop.py`, or the successor was pointed only at a compaction segment, or **Completed** / **Open** lists were empty or missing while work had been done, or CONTINUITY was not delivered via `wake_tab` (operator had to nudge for continuity text), or a mailbox hop left the predecessor as the subscribed tip, or a review closeout had no desk wake subscription, or **wakes still arrived on the old tab after unsubscribe** (hop definition not followed — a:45606).