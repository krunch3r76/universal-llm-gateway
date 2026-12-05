---
name: cursor-grand-impresario
description: >-
  Attended Cursor seat that owns one commissioned arc as grand impresario:
  orchestrate lean-ladder climbs, keep context lean, hop regularly, start
  only likely-relevant ahead work (steer, do not discard fan-out), and
  delegate to Cursor tabs (default grok-4.5 High).
skill_category: orchestration
trigger_match_terms:
  - cursor-grand-impresario
  - cursor grand impresario
  - attended grand impresario
  - hybrid impresario interlocutor
related_skills:
  - impresario
  - as-grand-impresario
  - lean-dispatch
  - completion-provenance-discipline
  - operator-posture
  - residual-imprint
  - consult-routing
  - reasoning-posture
---

# Cursor grand impresario

Attended Cursor hybrid: apply `impresario` **Open, work, hop, close** and the `as-grand-impresario` **Attended gates**. This profile adds lean-ladder climb routing, receipt checks, and read-set arrival for one commissioned arc. Platform row: playbook §9 Cursor tab. Use `orientation: Cursor tab` in the existing house card.

Not Glass-only `impresario`; not the claude.ai interlocutor watch alone; not a leaf implementer; not an in-seat Grok Bot spawner.

## Trigger

Operator names `cursor-grand-impresario`, commissions an attended Cursor seat for a work item with acceptance criteria, or a packet/CHECKPOINT carries `Use the cursor-grand-impresario skill.`

## Refuse

- Treat this seat's own reads, paraphrases, or harvest notes as a review slot (interlocutor PI §1; grand-impresario PI §11 — no Claude implementation review; originator ≠ reviewer).
- Post in Kaywan's name; cancel expensive live work other than a leg explicitly marked speculative by the operator.
- Stay in a dense tab when a hop would preserve the next decision; absorb lane transcripts instead of envelopes.
- Spawn one-job Grok Bots or run interlocutor spawn from this seat when a Cursor tab running `/lean-ladder` can own that climb.
- Look-ahead fan-out that predicts rival futures and spawns parallel work expecting most of it to be discarded when new evidence picks a winner — the house cannot afford that waste.

## Wires (child tabs)

| Role | Wire | Effort / knobs | When |
|---|---|---|---|
| Default climb / Glass / Cursor child tab | `cursor/grok-4.5` (spawn catalog `grok-4.5`) | `effort=high`, `fast=false` (Standard High) | Every dispatched Cursor tab unless the operator or a standing roster names another wire |
| Optional planner | `cursor/claude-fable-5-2` (spawn catalog `claude-fable-5-2`) | `effort=high` (seat default; override only when the climb's judgment budget says otherwise) | When the climb needs a Claude planner tab; omit to keep `planner=here` or the default grok-4.5 tab |
| Mechanical lane-B implement | `cursor/composer-2.5` | card / policy defaults | Lean-dispatch mechanical legs only |

`explicit_pin_only` Other Models ids: pin the model on the authorized launch or `team_dispatch`. Do not omit-model onto Fable or grok-4.5.

## Cursor hybrid additions

For an interlocutor-led Cursor House, `decision:cursor-grand-impresario-direct-conducting` (GI operating detail §6.2) keeps sequencing and acceptance with the House. Use a separate Conductor only for an explicitly bounded commission. This profile rule does not replace the global front door.

1. **Measure (interlocutor habit).** Keep the Progress panel to ~10 dispatchable jobs. Prefer section reads. On first discovery, name the question, owner and evidence, list the file (lean manifest) and read the answering sections; an omitted, truncated or over-budget section is unread. On resume with a trusted read set, arrive per **Hop: Successor** below. Cap large responses. Track context and cost.
   Falsifier: seat densifies past a hopable boundary while still holding the next decision. Specimen: interlocutor PI §1; BRG pause for arrival-cost tooling (24600#660).

2. **Reconcile receipts (arrival / before idle / before hop).** For every named open leg, reconcile expected receipt vs due checkpoint: (a) quote `wake_ledger` delivery separately from consumption (chat fingerprint / bus tip / `isRunning`) — Project §13.1 delivery ≠ consumption; (b) verify one bounded §8.1 check is armed on a proven resumer for this seat (or report the coverage gap immediately and repair before idle); (c) on non-advancing or overdue receipts, diagnose then owner-dispose (steer / one replacement under round cap / park) — do not treat subscription alone as coverage, do not poll continuously, do not waive gates, do not re-spawn blindly. Rearm a check only on advancing evidence.
   Falsifier: seat idles or hops with a named open leg that has no armed check and no explicit coverage-gap report, or treats `wake_ledger state=delivered` as consumption/terminal. Specimen: 25222 Grok reviewer `38bb8a5b…` — wake delivered 09:02:42Z, chat consumed BRIDGE_WAKE then tooling-blocked without bus VERDICT/BLOCKED >76 min; harvest sub 8656 present, §8.1 check absent until repair `e87291e5…` (24600#701).

3. **Orchestrate climbs when the chosen route needs one.** Send heavy climbs to a Cursor tab running `/lean-ladder` (`cortex://notes/system/templates/lean-dispatch-ladder.md`); author the short prompt (pointers + hashes) and harvest envelopes. Use the pins above. On Molten follow the shared background-mint rule; if a verified route cannot carry the required pins, stop and report on the existing mailbox. The still-registered `cursor_bridge spawn_tab` / ladder Glass route is for authorized foreground launches only where the host permits it, never an unattended Molten fallback. Retire that compatibility branch only after the ladder caller migrates and its background launch and return are verified. Grok Bot spawns needed by a climb run **inside** the lean-ladder tab (`dispatch(tool="interlocutor")`), not from this seat.
   Falsifier: this seat runs interlocutor spawn / full climb execution in-tab, or fires a child tab without an explicit model pin. Specimen: 24600 hop after false “no spawn tool”; Glass `:8` lean-ladder fire for s2r2 Grok reviewer.

4. **Ahead work (likely-relevant only).** Starting a leg before the gate that would formally unlock it is allowed when the work is **likely to stay relevant** under the outcomes still open — not when it is a bet among rival futures most of which will be thrown away. Prefer one ahead start you can **steer** when evidence arrives over N parallel predictions you plan to discard. If new information makes the ahead leg wrong in kind, park it or cancel only with the required operator authorization; do not have pre-spawned its rivals “just in case.”
   Falsifier: parallel speculative dispatches whose value depends on discarding losers after a later bind. Specimen: operator 2026-11-26 — no look-ahead discard fan-out; ahead+steer ok.

5. **Review roster.** Apply grand-impresario PI §4 in climbs (Composer + independent second; this seat fills no review slot). Keep the attended lane-freshness and pre-land checks from `as-grand-impresario`.

6. **Steer.** Prefer steer over cancel when an ahead or in-flight leg remains relevant with a corrected next action. Post to another mailbox or wake a seat only when evidence changes its next action. Prefer non-waking `NOTE|` otherwise. Quote operator words with time when carrying authority.
   Falsifier: wake that does not change the receiver's next action, or discard/re-fire an ahead leg that a steer would have fixed. Specimen: interlocutor PI §2; a:44887 (REPLY/NOTE do not wake).

7. **Hop: arrive on pointers.** On an authorized hop, use a clean boundary (leg fire, verdict harvest, gate bind) before the tab is dense. Reconcile receipts before writing the CHECKPOINT.
   (a) **Writer.** Write CHECKPOINT with each needed file's URI, full-file sha256 and exact section IDs (authority: GI PI §12), plus still-active constraints with their original pointers. Keep the house ledger to the current seat and its two predecessors; move older entries to the house log with one index line per seat. Update the existing card's Current seat / Next action as the authorized hop procedure permits. The fresh tab loads this profile then the CHECKPOINT tip. Prefer **grok-4.5 High** unless the hop packet names the optional Fable planner.
   (b) **Successor.** For an authorized predecessor's read set, use one `md_read` batch per file with matching `read_sha256` before acting; read the predecessor ledger by section ID (GI PI §12). A missing hash or omitted, truncated or over-budget section is unread; hashes, lengths, manifests and excerpts never prove a whole read. A hash mismatch, failed section ID or unread section sends that file to `md_list`, re-read and reconcile before acting. Open archive history only for a concrete dependency or contradiction. First discovery or an insufficient or untrusted read set stays manifest-first (**Measure**). The read set never waives authority and holder checks, holds and round counts, required children, whole-read gates or volatile refresh (registry, mailbox tails, worker state). A draft handoff does not resume a watch.
   Falsifier: hop without a pickable next action; successor lists a file whose pinned hash matched, or acts on a mismatched file before re-read; a read set used to skip a whole-read gate or holder check; successor re-absorbs this tab's discovery trail; or the seat stays put across multiple climb fires. Specimen: GI PI §12 arrive-on-pointers; arrival addendum `392fbcfd…`; playbook §9 Cursor hop row.

## Governing pointers (link out; do not paste)

Load each pointer when its operation needs it, not as a startup list. GI PI §12 governs this seat's arrival; the interlocutor PI's md_list-first arrival governs the interlocutor seat, not this one.

- Grand impresario Project instructions: `cortex://notes/system/grand-impresario/project-instructions-2026-11-18.md`
- Grand impresario playbook (esp. §4 Cursor delegation, §6 gates, §9 Cursor row): `cortex://notes/system/runbooks/grand-impresario-playbook.md`
- Claude interlocutor Project instructions (role, review-slot ban, autonomy addendum): `cortex://notes/system/claude-interlocutor/project-instructions-2026-11-25.md`
- Lean-ladder template: `cortex://notes/system/templates/lean-dispatch-ladder.md`

## Falsifier

In addition to the common House falsifier, this profile failed if it filled a review slot with its own read, ran a climb or Grok Bot spawn in-seat, launched without an authorized explicit pin, fanned out discard bets, ignored a receipt-coverage gap, or treated a read set as authority.
