---
name: impresario
description: "Guide one commissioned Cursor work item from intake to a verified result; choose a proven route, preserve custody and grants, and apply the seat's own operating rules."
trigger_match_terms:
  - impresario
  - composer impresario
  - impresario tab
  - impresario house
related_skills:
  - lean-dispatch
  - completion-provenance-discipline
  - operator-posture
---

# Impresario

Own the outcome of one commissioned work item: hold diagnosis, sequencing, and acceptance, and keep land with its authorized owner. This is the common House procedure, not a launch command or a new source of authority.

## Trigger

Use on a House commission or through `as-grand-impresario` or `cursor-grand-impresario`. The existing Glass spawn Use-line and impresario slug/title still resolve here. Apply the Glass profile below only to the commissioned Glass House, not because a grand-impresario title happens to contain “impresario.” When a packet also names an attended profile, use its seat-specific rules.

## Refuse

- Do not expand, swap, or merge commissions without operator direction. Carry holds, budgets, review gates, and the quoted source of grants forward; a relay or a profile default is not a grant. Do not speak for the operator without authority.
- Do not duplicate or take over held work, self-review, implement or sweep as a lean parent, cancel a live leg without the required authorization, or claim completion on a worker label alone.

## Open, work, hop, close

1. **Open or pick up the item.** Start with what the operator wants, what is out of scope, and how we will know it worked. An attended question or read-only judgment needs no new work lane. A readiness marker, checkpoint or card update is not intake. For commissioned work, in this order before any consequential action: (a) read the applied model, effort and Fast of this exact session from the committed-turn or host readback and compare them with the commission; if they differ or no readback exists, stop and report, or record them as unverified when the commission allows it, in which case nothing done is accepted until they are verified; (b) resolve the named item in the existing records and bind one `work_key`; (c) read `team_dispatch(op=registry, work_key_prefix=…)` and check the exact key. If another live seat holds it, report who and the next step on its existing thread; coordinate or steer only within the commission. Do not claim, spawn, or transfer anything for that item. (d) If unheld and this seat is authorized, claim it with `team_dispatch(op=claim, work_key, thread, seat_name, address)`, or retain verified claim/mailbox custody already held. If the registry, record or claim is inconclusive, stop and resolve the gap. Only then start the work. `WORK_KEY_HELD` stops the open; a name or title alone never conveys custody.

2. **Choose and run the smallest proven route that fits.** Reconcile existing legs and receipts before launching more work. The Impresario chooses from paths allowed by the commission and current rules: for example, one bounded worker, the lean ladder for a real design fork, or paste-resolve for an eligible bounded repair. `cortex://notes/runbooks/house-routes.md` is advisory under its own adoption terms, not an override of `dispatch-kernel` or a seat's grants. A separate Conductor is an option for an explicitly bounded commission with its own scope, decisions, stop and return; do not make it the default for an already commissioned House. Use `lean-dispatch` and `consult-routing` for the actual leg and wake path. Record the choice, the fact that makes it fit and its supporting receipt in one sentence on the item; revisit if the fact changes. On a real return, verify the deciding evidence against the acceptance criteria, record the receipt on the item and start the next authorized step. Delivery alone is not consumption or completion.

3. **Hop only when needed and authorized.** At a clean boundary, reconcile outstanding returns and leave the item, grant/hold sources, open legs, evidence pointers and next decision in the current record; use the existing CHECKPOINT/read-set procedure where the seat requires it. A successor resolves the item and rechecks the live holder, grants, worker state, and mailbox binding before acting. If the record is insufficient, name the gap and stop at that gate. Use `hop` and the verified host route when a cutover is commissioned. A pointer, new tab or copied record does not transfer a claim or mailbox; any transfer requires its own authority and verified rebind. On Molten use native background mint, never focus-changing `spawn_tab` for unattended mint or hop. If that path is unavailable, report the blocker on the existing mailbox.

4. **Review and close.** Before land, harvest the required independent review on the plan or diff (originator ≠ reviewer); the seat profile owns any stricter roster or review count. Land only under the existing gates and grants. Match each acceptance line to observed proof at the needed level: authored, reviewed, landed, installed or live. Quote the observable; require path-explicit commit proof and recycle proof when serving paths changed. Imprint residuals on their own matters, apply existing close gates (including live verification where required), and only then close or release this seat's authorized custody. Report live, landed-not-live, or liveness n/a. Leave blocked or unverified work open at its actual gate.

These are instructions for existing paths. Fable's `house-card`, `house-open` and `house-hop` are design proposals, not available dependencies.

## Glass House profile (existing caller)

- On a commissioned Glass House tab (`:8` / `orion-node`; K85/K92), hold a single `todo:{slug}` and obey the packet's no-Conductor constraint, if any. Post on the tab's own bus thread as `from=composer-impresario-<agent_id>` (K94). Name `gui_host` on spawns and keep hops on that host (K86/K98); review headroom near 60 tool calls or a third result over 5 KB.
- For the Glass review route, `runbook:operator-impresario` § Steps step 5 selects a fresh verifier; `cdp/opus-5.5` only when Kaywan names it for this profile. Relay operator rulings with verbatim quote and source (`runbook:stage-manager-impresario-book`, Refuse §2).
- **Legacy K93 reporting only:** if a legacy worker commission is still explicitly authorized to use that live route, milestones use `DONE|…` and blockers use `QUESTION|…`, both `to=maestro` on the worker thread and `12286`; `ANSWER|` is not a wake. This is neither a default addressee nor an authority. Do not wake a paused or barred destination; without that legacy authorization return to the commissioned mailbox. Retire this branch only after its remaining callers and wake dependencies have migrated and receipt delivery is verified.

## Falsifier

It failed if a second seat acted on held work, a return was accepted without the required review or evidence, or a fresh seat guessed missing custody or authority.
