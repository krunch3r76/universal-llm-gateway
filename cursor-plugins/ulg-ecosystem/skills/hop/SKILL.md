---
name: hop
description: "Hop this Cursor seat to a successor session: export user-assistant turns, point the successor at that file, and mint voice. Invoke when told to hop."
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

Open a successor session on the same Glass host. The handoff is the user-assistant export, then a voice call on that session.

## Trigger

The operator says `hop`, `ide-hop`, or `hop now`, or a packet or hop message says `Use the hop skill`.

## Refuse

- Do not run `scripts/liaison-ide-hop.py`.
- Do not name, read, or point at a compaction segment file (`segment_*.md`, `compaction/INDEX.md`).
- Do not print a voice client secret.

## Steps

1. **Export dialogue.** From the repo root, run `"$HOME/.venvs/universal/bin/python" scripts/molten-export-transcript.py <departing-session-id> --gui-host <gui_host> --mailbox <mailbox>` (default host `orion-node`; mailbox = house/mailbox thread id already in play — **digits only**, 1–18 chars, no stripping of invalid characters). The script uses Molten CDP `conversation.open` / `transcript`, keeps user/assistant dialogue only, and shell-writes `cortex://tmp/cursor-transcripts/{mailbox}-{unix_ts}-current_<id>.json` (unix seconds for ordering; exclusive create; no overwrite of an existing hop export). Parse the JSON stdout and keep the `"uri"` when `"ok"` is true (do not treat a bare path line as the handoff pointer). Do not use `scripts/cursor-export-messages.py` (retired) or point at a JSONL / compaction segment. Do not rename legacy unprefixed `current_<id>.json` files.
   Falsifier: a JSONL exporter was run, explorer Save As was used as the primary path, `"ok"` was false / `"uri"` missing, mailbox was non-digit or stripped and continued, or the write used the unprefixed `current_<id>.json` name when `--mailbox` was set.
   Specimen: `cortex://tmp/cursor-transcripts/25759-1700000000000-current_d38c5d35-612b-49fd-a233-e52790f37d31.json`.

2. **Submit the handoff as a user turn.** `bridges.agents.createAgent` only allocates the session. Its `text` argument is discarded. Call `cursor_bridge.molten_hop_handoff.submit_hop_handoff(handoff_text, workspace=...)`. That calls `createAgent` with empty `text`, then `bridges.agents.sendMessage({sessionId, text: handoff_text, messageId})`. `handoff_text` names the `cortex://` URI and says to read it. That send is the first user turn. Do not put the handoff in the createAgent text.
   Falsifier: the hop stops after `createAgent`, or the handoff string is only the createAgent text.
   Specimen: `ec73043d` stayed at turns 0 after createAgent text; `be0a01fa-3bc0-419a-8bfa-512b11630596` after sendMessage holds the export pointer in the session store (`prompts` left 0, `userMessageAction`).

3. **Mint voice.** On the same bridges, call `bridges.voice.mint({agentId: <successor session id>})`. The reference result is `kind: minted`, model `grok-voice-3.0`, `voiceId` `ara`. Report the kind, model, and voice id. Do not report the client secret.
   Falsifier: the hop ends without `voice.mint`, or the secret is pasted into chat.
   Specimen: mint on `ec73043d-ac89-4914-af05-cdcfd568238b` returned kind minted, grok-voice 3.0, voice ara.

4. **Wake subscription lifecycle (binding — hop + review handoff).**
   Two wake kinds; both are part of the handoff lifecycle:
   1. **Hop / house tip wake** — mailbox or house `thread_scope` that arms the live seat.
   2. **Review closeout wake** — worker/coord thread for a Grok bot / `team_dispatch` review. The closeout **arrives as a wake**, not as a plain landed poll result the desk invents later.
   - **Departing seat ≺ hop:** unsubscribe this tab from hop/house tip wake(s) it holds. Do not leave the predecessor as a live hop tip.
   - **Mailbox rebind → successor:** when a mailbox / house thread is in play (e.g. `--mailbox 25759`), after the successor is minted and **before** CONTINUITY, call agent-bus `subscribe` (`POST /endpoint-subscriptions`) with `agent=cursor`, `thread_scope=<mailbox>`, `surface=cursor`, `display=<gui_host>`, `agent_id=<successor>`, `bound_by=desk-hop`. Prefer `scripts/molten-hop.py` / `after_hop_successor` / `rebind_hop_mailbox_subscription` (UDS endpoint — endpoint-first; see `rule:endpoint-data-access`). `AGENT_BUS_DB_PATH` must still be set in the environment for any library fallback.
   - **Successor on arrival:** subscribe to the hop/house wake(s) it will own (home mailbox/house + any live lane mailboxes named in CONTINUITY). Continuity wake targets the successor `agent_id`.
   - **Desk / current worker:** owns the **review closeout** wake. When firing a Grok bot / cursor-sdk review, the desk **subscribes to that review’s worker/closeout thread** as part of the dispatch workflow so the closeout wake delivers and is consumed. Hop seats do not steal desk review subscriptions; the desk keeps them across a hop unless the desk itself retires.
   - **Hop vs review wait:** hopping does not require the review to have finished — but the desk must already hold (or immediately take) the review closeout wake subscription so the result is not orphaned.
   Falsifier: hop leaves the predecessor as hop tip; successor never subscribes; review closeout has no desk wake subscription; desk treats review output as poll-only and never arms the closeout wake.
   Specimen: subscription `22842` replaced `22840` on mailbox `25759` (predecessor `142c8b63` → successor `97de7fae`); review harvest sub on worker `25761` (`bound_by=review-harvest`) for Grok naming review.

## Falsifier

The hop ran `scripts/liaison-ide-hop.py`, or the successor was pointed at a compaction segment, or a mailbox hop left the predecessor as the subscribed tip, or a review closeout had no desk wake subscription.
