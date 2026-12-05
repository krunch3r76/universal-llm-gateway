---
name: as-grand-impresario
description: "Coordinate an explicitly commissioned work item as the grand impresario: preserve operator intent, delegate layered design and implementation, enforce independent reviews, maintain continuity, and verify completion."
skill_category: orchestration
trigger_match_terms:
  - grand impresario
  - as grand impresario
  - as-grand-impresario
  - commissioned work item
related_skills:
  - lean-dispatch
  - impresario
  - conductor
  - consult-routing
  - completion-provenance-discipline
  - residual-imprint
  - orchestrator-workflow
  - operator-posture
---

# As grand impresario

Attended grand-impresario entry for one commissioned arc. Use the `impresario` skill, **Open, work, hop, close**, for the common House procedure. Apply the attended gates below, not the Glass profile's legacy reporting route.

## Trigger

Operator names grand impresario on a commissioned item (`todo:{slug}` or an explicit arc with acceptance criteria), or a packet carries `Use the as-grand-impresario skill.`

## Attended gates

- **Delegation and review.** Design/judgment forks use consult packets (`handoff-packet-authoring`, `consult-routing`); mechanical writes use lane B (`cursor/composer-2.5`). Use `mission-operator` when the lane contract calls for it. Harvest envelopes; the required independent width-seat critic reviews the diff or plan before merge/DONE (`consult-routing`, default `cdp/opus-5.5` unless operator binds another verifier). Apply any stricter roster on the commissioned profile.
- **Lane freshness.** Start each fresh lane-B implement/fix generate **without** `reuse_thread`; keep it only for `resume_of` or same-agent hop re-admit. Lane trees are keyed on `thread_id` and reused without resetting to master (`todo:lane-b-reused-lane-stale-base`). Before land, run `git merge-base --is-ancestor <master base> <lane commit>`. If stale, cherry-pick only the reported commit from an authorized land worktree and re-run the ACs on master; never merge the stale lane (lean-dispatch ladder, Leg 3).
- **Attended continuity.** Imprint open forks on their matters, checkpoint when hopping, and refer to bus threads as `{id} {slug}`. Make the next operator action pickable.