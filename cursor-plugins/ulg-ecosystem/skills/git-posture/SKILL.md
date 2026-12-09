---
description: "On coding sessions — file existence, canonicality, authorship, done-ness, work-complete finishing (land → commit → recycle), git CLI, cursor-sdk implement substrate truth before inferring state, dirty_master, or a land that says refusing merge-out. Overlap: commit both sides, then merge; never stash or restore."
---

# Git Posture & Truth Substrate

## Dirty ≠ blocker (operator 2026-10-06)

```
dirty(checkout) ⇏ halt(land ∨ recycle ∨ finish ∨ continue)
foreign_dirty ⇒ ¬stage_in_my_commit ∧ ¬checkout_HEAD_-- ∧ ¬stash
foreign_dirty ⇏ "leave dirt alone" as a closeout product ∨ work halt
```

Path-explicit staging protects peer bytes. It does **not** make porcelain a
gate. Do not narrate "left unrelated dirt alone" as evidence of discipline —
that phrase is noise. Name foreign dirty paths only when they collide with
*your* land paths (then § Pre-land dirty tree: commit overlapping → merge →
keep-both). `restart-drain-discipline`: a dirty tree never skips a needed
restart. Specimen over-read: a:38445 tab treated charter "leave ide_hop WIP"
plus this skill's "never clobber" as a standing halt and re-announced it.

## When to read

Read on:
- "does X exist / is X canonical / is this mine / is this done?"
- before git CLI or `git_*` MCP on the shared checkout;
- before landing a Lane-B branch (§ Land = merge, never copy);
- before inferring service failure from uncommitted or dirty git state;
- before cursor-sdk implement dispatch or git-integration-worker diagnostics;
- when handoffs, consults, reviews, or packets touch repo state.

Default substrate: **attended Cursor IDE** edits on the live shared checkout
(`GIT_INTEGRATION_SOURCE_REPO`, default `universal-llm-gateway`). **cursor-sdk
generate:** pass `lane="B"` for every top-level admit, including read-only.
`sdk_mode=plan` is refused at admit. A throwaway worktree is the default checkout. Lane A is the
exception (`CURSOR_LANE_B_SCOPE_REFUSED`, or an explicit operator request for
shared master), not the lane for work that writes nothing. Omit is not Lane B:
empty `files_expected` + omit → Lane A.
Explicit `lane="A"` (named exception + one-line reason) or out-of-repo stays on
the shared checkout. Caller recipe: `consult-routing` § cursor-sdk checkout lane.
These rules bind unless the operator directs otherwise.

**Sole-checkout corollary:** this seat assumes one live shared `master`
working tree and **¬intersecting parallel writers**. Do **not** `git stash`
or otherwise isolate the tree to A/B against clean HEAD or to “protect”
phantom peers — read the on-disk tree; treat out-of-scope test/git noise as
pre-existing. Land uses merge + conflict resolution (§ Pre-land dirty tree).
There is **no** stash exception.

## Destructive narrowing — forbidden (dispatch seats)

**General test (binds judgment, not just the blocklist below):** an operation
is **forbidden** if it can destroy bytes that exist **nowhere else**.
Untracked files, unstaged edits, and unpushed stashes are all “nowhere else.”
Committed work on a lane branch is not — it survives in git object storage.

**Illustrative blocklist** — all forbidden against a dirty shared checkout
when the bytes at risk are not yours to discard:

| Command | Why |
|---|---|
| `git checkout HEAD -- <path>` / `git checkout -- <path>` | Discards working-tree + index changes with no recovery |
| `git restore <path>` / `git restore .` | Same class as checkout |
| `git reset --hard` | Wipes index and working tree |
| `git clean` (any flags) | Deletes untracked files permanently |

**Substitute required:** when incoming lane paths collide with dirty WIP,
§ Pre-land dirty tree — commit overlapping, then `git merge`, resolve keep-both.
**Never stash instead of merge.** Prohibition without substitute invites
`checkout HEAD --` improvisation (lane-10391, below).

## Pre-land dirty tree — merge, resolve keep-both

When landing a Lane-B branch onto a dirty shared `master` checkout, **never**
discard foreign WIP and **never** stash to clear merge paths.

```
dirty ∩ incoming:
  commit overlapping paths (path-explicit) ≺ git merge cursor-sdk/lane-{thread}
  conflict ⇒ keep both
¬ stash
¬ checkout HEAD -- / restore / reset --hard
peer ∩ ¬incoming: omit from *this* commit/stage; merge proceeds
  (¬ "halt until clean"; ¬ closeout line "left dirt alone")
```

FF only when those incoming paths are clean. A collide is a merge commit with
an explicit keep-both resolution, not an FF after hiding dirt.

| Bind | Statement |
|---|---|
| **Merge, don't hide** | `git merge` is the land. Stash is not a land path and not a substitute for a conflict |
| **Keep both** | On conflict, keep lane bytes and peer bytes. Do not `--ours` / `--theirs` a collide |
| **This-seat stash** | If this seat created a stash (forbidden): `stash pop` same turn and resolve keep-both. Never leave it unpopped |
| **¬ pop foreign** | Do not `stash pop` an unknown or other-lane entry onto the live tree (9882). List it; recover via throwaway worktree if the operator wants those bytes |

**Worked example — lane-10391 (agent-bus:10391, dispatch `auto-f403825296d3`,
landing `29ea5af5` onto master, 2026-09-08):** shared checkout
`/mnt/torus/projects/universal-llm-gateway` was dirty across ~20 paths. The
seat needed a clean merge and ran `git checkout HEAD --
libs/orchestrator_handoff/queue.py libs/orchestrator_handoff/test_orchestrator_handoff.py`
**twice** to clear the way. Evidence of loss: pytest before the reset
reported **10 passed**; after, **4 passed**. Six tests plus associated
`queue.py` integration WIP, authored in an attended IDE session (test file
mtime `19:03:49Z`), were destroyed. The missing rule was **commit overlapping
then merge, keep both** — not stash. The seat honoured its no-widen-scope AC;
the failure was a missing substitute, not a disobeyed one.

## `git stash` — repo-global; banned on every substrate

`refs/stash` lives in the repository's **common** `.git` dir, shared by
**every** worktree — the attended shared checkout, every Lane-A dispatch,
and every Lane-B isolated worktree alike. A Lane-B worktree isolates the
working tree and index; it does **not** isolate `refs/stash`. `git stash
pop` inside one lane can silently apply a **different lane's** (possibly
stale or crashed) stash entry.

Ground: agent-bus:9880 turn 24 (cdp/fable-5.1-high REVIEW, 2026-09-02) — a
Phase-1 implement dispatch (thread 9882) crashed mid-`git stash pop` and
left its `stash -u` entry unpopped. A **later, unrelated** Phase-2 implement
dispatch (thread 9895, different lane, different day-part) ran its own
`git stash && pytest && git stash pop` as a self-devised A/B check against
already-committed work; since it had nothing of its own to stash, the pop
grabbed thread 9882's stray entry instead, producing a spurious merge
conflict the dispatch then had to `checkout --ours` / `reset` / `checkout
HEAD --` its way out of. The commit landed clean only because the
dispatch's recovery happened to discard exactly the conflict artifacts and
nothing else — verified after the fact via `git diff --stat` against the
branch point and a reflog read; it was not verified *during* the recovery.
This is the **second** dispatch in the same arc bitten by stash
(`agent-bus:9882` crashed inside the pop the first time).

`∀ substrate ∈ {Cursor IDE, cursor-sdk Lane A, cursor-sdk Lane B}: ¬git_stash`
for A/B, verification, land, or "protect my edits". No pre-land exception.
Use instead:

| Need | Use |
|---|---|
| Compare current work against a baseline commit | `git diff <base-sha> <head-sha> -- <paths>`, or a **second, throwaway** `git worktree add --detach <sha> <tmp-dir>` — never touch the live worktree's stash |
| "Did my change break this test?" | Run the test at HEAD, then at `<base-sha>` in a separate detached worktree; diff the two result sets. Delete the throwaway worktree when done (`git worktree remove --force <tmp-dir>`) |
| Preserve uncommitted edits before a destructive op | Commit them (path-explicit) — commit is cheap and is never a human permission gate (see Commit posture); do not reach for stash as a "cheap commit" |

## Shared checkout concurrency (G6 — operator bind 2026-08-04)

Evidence: `todo:concurrency-policy-honesty` gate refused at N=1 (agent-bus:6792).
These binds describe **tested reality**, not aspiration.

| Bind | Statement |
|---|---|
| **Authorized-but-off** | Operator multi-writer on Lane-A is **authorized by policy** (`CURSOR_SDK_OPERATOR_MULTI_A_ENABLED`) and **disabled in practice** — effective limit held at **1** while F-1 (collision detection), F-2 (read-isolation fence), and F-3 (sound authorship attribution) remain open. Do not blur this into “supported” or “forbidden.” |
| **Path-explicit commit** | On the shared checkout, staging is **path-explicit** — `git_commit(paths=[…])` / path-scoped `git add`. **`git add -A` and any whole-tree stage defeat the safe API** even when `commit_paths` is correct in isolation; a safe API plus an unsafe habit is an unsafe system. Name the defeat explicitly. |
| **Supersede under multi-writer** | When **more than one live write lease** is active, supersede **refuses to restore** peer paths and reports **`unrevertable`** — cancel is not a clean undo while peers are running. |
| **Scoped counts** | Any scalar that is scoped or projected (**`write_capacity`**, **`tree_residue`**, closeout **`shipped`** with failing gates, propagation **`proof`** pre-filled before execution) must **publish its scope** in the same surface. A number whose evidence contradicts its label is a defect, not a display bug. |
| **Board posture ≠ writer count** | SDK board classes **`parallel`**, **`nested`**, and **`id_split`** name **relationship among live rows**, never concurrent **writer count**. Writer census = ledger **`live_writers`** / **`active_by_lane`** only (`id_split` legend already states this — treat it as the standing rule). |

## Invariant — truth substrate is on-disk tree + Cortex + live process, not git

- What exists / what file says: on-disk working tree.
- Provenance / decisions: Cortex/RAG.
- What is live: running process, verified by load-event + probe.
- Git: checkpoint/transport layer, not project index.

This repo is gitignore-heavy by design: `tasks/` and most `docs/` are intentionally untracked. `not_git_tracked ⇏ unreal ∨ noncanonical ∨ undone`.

`question ∈ {exists, canonical, mine, done} ⇒ answer_from(tree_read ∨ cortex_read ∨ live_probe) ∧ ¬answer_from(git ls-files/status/log)`.

Inferring existence/canonicality from git state is a category error. No established git workflow is the default; this is not an omission to patch.

## Positive corollaries

- Commit is not the gate between edited and running (disk is executable). On-disk is real for handoff. On work_complete, path-explicit commit of session paths is a required finishing act, not optional bookkeeping and not a human permission ask. `¬wait ∧ ¬handoff_to_human_to_commit`.
- Liveness = loaded in running process. Verify with load-event + probe, not tree or commit.
- Probe by reading, never mutating. Decide "mine vs pre-existing" from file/traceback, not `git stash` / `checkout` / `reset`.
- Revert is scoped + explicit. One owned path per call; never `checkout -- .`, `restore .`, or `reset --hard` in shared checkout. Attended editor ⇒ prefer undo/revert UI.

## Deploy / live vs commit (BINDING — operator 2026-08-01)

**Commit status is not what makes code executable at any stage.** Propagation /
`sync_restart` of **non-committed** working-tree edits **is live** on this fleet
when the process has been restarted — the load event reads filesystem source, not
`git checkout`.

| Stage | What actually runs |
|---|---|
| **cursor-sdk dispatch (Lane B default)** | Isolated Lane-B worktree on disk (`cursor-sdk/lane-{thread}`) |
| **cursor-sdk dispatch (`lane="A"` or out-of-repo)** | Live shared checkout on disk |
| **Attended Cursor IDE** | Live shared checkout on disk |
| **Host services** (`git_integration_worker`, `cortex_api`, `stargate`, `rag`, …) | `sync_restart` respawns a subprocess with `PYTHONPATH` pointed at the checkout |
| **Gateway** | Bind-mounted source in the container |
| **MCP** | `docker cp` from workspace into `/app`, then restart — still filesystem source, not `git checkout` |

`landed ≠ live` means **the process has not been restarted yet** — **not** “the
change isn’t committed.” A `sync_restart` picks up whatever is on disk at restart
time, committed or not.

Commit enters only for explicit git workflow (`git_integrate` / `git_land`, arc
worktrees, closeout HEAD attribution). It is **not** the gate between “edited”
and “running.”

There is one stronger reporting class: `live@<sha>`. Use it only when the
deployment paths were committed path-explicitly **before** the attributed
restart, the restart and health probe completed, and the live probe shows
`code_ref_satisfied` (equal or ancestor) plus process identity movement. Disclose
relevant dirty paths or served-ahead-of-HEAD state; do not imply exact clean
attribution.

A dirty-tree restart may load code (disk is executable). That is **exceptional
mid-arc verify**, not the ordinary-live default and **not work_complete**.
Report it as ordinary `live` plus tree state, never `live@<sha>`, and do not
emit a work-complete claim until the path-explicit commit has landed in the
**same turn**.

A later commit does not upgrade an earlier dirty-tree `live` to `live@<sha>`.
That class needs a **new** recycle after the path-explicit commit. Finishing
work **is** go-live (`restart-drain-discipline` proof loop): land → path-explicit
commit of session paths → recycle serving processes + graph stamp. Recycle-from-
dirty-tree is retired as the ordinary-live default. `live@sha` is already this
order. Cursor IDE agents **never** close work-complete with served paths still
uncommitted. A mid-arc checkpoint `commit` and `/session-end` are not
work-complete (`decision:go-live-proof-loop`).

**Anti-patterns this kills:** treating uncommitted-but-restarted code as illicit
“live-ahead-of-HEAD”; refusing to propagate because tree is dirty; building FATAL
gates that equate `served ≠ git HEAD` with a broken fleet when the shared
checkout is intentionally dirty and was restarted; narrating “left dirt alone”
as a finishing claim. Served-vs-HEAD deltas on a dirty live checkout are
**topology-expected**; ownership / handoff of foreign WIP is path-explicit
staging discipline (§ Dirty ≠ blocker), not a halt and not proof that
live-without-commit is defective.

Doctrine: `decision:checkout-disk-is-executable`.

## Default implement lane

In-repo implement uses lane B.

| Surface | Where work lands | Git protocol |
|---|---|---|
| cursor-sdk generate (regime on, in-repo, `lane="B"`) | Lane-B worktree (`cursor-sdk/lane-{thread}`) | Commit on the lane branch; declare `land_disposition` on closeout |
| cursor-sdk generate (`lane="A"` or out-of-repo) | Live shared checkout | Path-explicit commit on `master` when checkpointing |
| Attended Cursor IDE | Live shared checkout | **Lane A hygiene (operator 2026-08-28):** path-explicit commit of *this-session* authorship often, **or** put *new* implement on `lane="B"`. ¬ leave this-session dirt on shared `master`. ¬ remint work already authored on A onto B (commit A, or leave as peer WIP). On-disk tree = truth. Commit ≠ human permission gate; on work_complete it is a required finishing act. |

`lane=` is required on top-level cursor-sdk generate except `nest_under` /
`resume_of` inherit. Empty `files_expected` + **omit** selects Lane A
(`select_lane` `opt_out`) — do not headline omit as Lane B. Caller recipe:
`consult-routing` § cursor-sdk checkout lane.

## Stay on one designated tree (Lane B)

Reuse the **same** Lane-B worktree when **any** predicate holds:

| Predicate | Meaning |
|---|---|
| `nest_under` | Nested dispatch inherits the parent's worktree |
| `resume_of` | Resume dispatch inherits the parent's worktree |
| same `thread_id` + `lookup_lane_worktree` | Prior dispatch on this lane already minted a tree |

**One arc, one tree** — sibling dispatches on the same arc share a branch/worktree
unless the packet explicitly starts fresh. **One todo, one tree** is the default
for unrelated todos. Same-file parallel work on one arc defaults to
`nest_under`/reuse, not two trees plus land-time merge.

## `git_*` MCP (headless only)

`seat ∈ Cursor_IDE ⇒ ¬git_*_mcp` — editor apply + routine commits instead.

When the operator directs headless `git_*` tools (relay → `git-integration-worker`):

| Tool | Use |
|---|---|
| `git_commit` | **Default.** Path-explicit commit on the live shared checkout. Never `--all`. |
| `git_status` / `git_diff` | Fingerprints / dirty check when needed for a gated call |
| `git_integrate` / `git_land` | Operator-gated merge primitives only when the operator has an arc to land — not the default implement path |

**`git_integrate`/`git_land` first-call footguns (friction, agent-bus:7323 F1/F8):** both require
the worktree to be checked out on a branch literally named `arc/{arc}`
(`libs/git_integrate/validate.py` — `expected_branch = f"arc/{arc}"`) plus positional
`approval` + `expected_diff_sha256` args; neither call creates that branch or worktree.
Mint it explicitly before the first call: `git worktree add -b arc/<slug>
<worktree-path> <source-branch>`. If the worktree was torn down or never materialized
between gate-prep and the land call, the first call 404s `worktree_missing` — remint
from the branch and retry.

**`git_commit` recipe (live checkout):**
1. `git_commit(worktree_path=<live master checkout>, expected_branch="master", paths=[…], dry_run=True)` → `expected_paths_sha256` + numstat
2. Operator reviews → `git_commit(…, approval, expected_paths_sha256, commit_message=…)`

`approval ⇔ fingerprint`. Re-run dry_run if paths/diff changed. `¬git_land` / `¬git_integrate` for ordinary master checkout work — those verbs are merge primitives, not “commit on master.”

Authority: `decision:lead-agent-git-integration` (atomic gated primitive). Routine IDE/shell commits of reviewed work remain ungated policy (`core_ws` §User Approval).

## Commit posture

Commit is **not** a human permission gate and **not** the difference between
edited and running. Absence of commit does not mean the bytes are unreal.
On **work_complete**, commit **is** a required finishing act the seat performs
without asking: land → path-explicit commit of session paths → recycle.

A user rule of the form "only create commits when requested" forbids
opportunistic or unrelated commits (foreign WIP, `--all`, drive-by cleanup).
It does **not** veto the work-complete finishing contract.

**IDE / shared-checkout hygiene (operator 2026-08-28):** this-session authored
paths on Lane A should not sit dirty. Path-explicit commit often, or send
*new* implement to `lane="B"` and land. `dirty(A) ∧ authored_on(A) ⇒ commit(A) ∨ leave_as_peer_WIP` — never a second writer on B for the same hunks.

Named workflow or operator ask still defines merge/release. Sporadic *foreign*
dirt remains peer WIP (`shared-checkout-housekeeping`) — never `--all`.

**Named workflow — lane A regular commit (6642):** cursor-auto ↔ operator-proxy
closeouts carry a fail-closed ``checkpoint:`` disposition
(``committed <sha> paths=N`` | ``nothing_authored`` | ``deferred: <reason>``).
Commit is the attribution-clearing act: path-explicit from the episode
authored-path set (dispatch ``wt_baseline`` delta), never ``--all``, never
foreign WIP. ``tree_residue: N`` counts dirty paths not in that set. Commit
is disclosure on closeout **and**, when the closeout claims work_complete, a
required finishing act. ``deferred:`` stays legal for *foreign* WIP and for
mid-arc checkpoints that are not claiming done — not for skipping the
session-path commit on a work-complete claim.

## Land = merge, never copy (operator bind a:29557, re-bound 2026-09-02)

Under K43, hub land is notice-only: a missing bound APPROVE warns, records an override, and allows the merge; review runs post-land. `REQUEST_CHANGES` is a forward fix, not a revert.

`∀ land(lane_B): git merge cursor-sdk/lane-{thread}` — FF when incoming paths
are clean on master; otherwise commit overlapping dirty paths, merge, and
resolve keep-both. **Never stash instead of merge. Never leave a stash unpopped.**

### Reviewed tip whose fast-forward failed

When a fast-forward of an already-reviewed tip fails because `master` advanced, re-read the live `master` tip. If that advance does not touch the reviewed paths and raises no rule conflict, land with `git merge --no-ff <reviewed_sha>` so the reviewed SHA stays a parent. Do not replay the diff into a new SHA. Do not run a second review.

Path-disjoint is not enough to call the advance safe. Before that merge lands, run on the merge result the reviewed diff's own tests plus every test module that imports a module the diff touched. A red test means reconcile and re-review, the same as path overlap or a rule conflict.

That merge is forward-only, as defined in § Forward only. Do not reset, rebase, or force the shared branch to manufacture a fast-forward.

Authority: **a:29557** (`confirmed`, `user_statement`, 2026-08-15, ring
agent-bus:7281) — *"lane work reaches master by MERGING the lane branch … not by
`git checkout <branch> -- <paths>` + commit on the shared master checkout."*
That bind lived only as an assertion on an unrelated todo, so it never reached
this skill or the resident kernel and the copy shape recurred twice more
(arc 9912 R2/R3). It is doctrine here now.

**Copies are not lands.** `git checkout <branch> -- <paths>`, `cherry-pick`, and
hand-retyping lane content all put the right bytes on master while failing the
two things a land is for:

| Failure | Why it bites |
|---|---|
| **Silent clobber of peer WIP** | `git checkout <branch> -- <path>` replaces the working-tree file with **no conflict raised**. Uncommitted parallel WIP on that path is gone. A merge would have stopped and asked. |
| **Unrecorded ancestry** | The lane branch stays unmerged, so `git cherry` never marks it patch-equivalent, merged-ancestry GC never fires, and GIW keeps an attributed **branch debt** on a lane whose work is already shipped. |

**A blocked merge is the signal to reconcile, not to route around git:**

1. `git status --short <paths>` — is the dirt yours, traceable peer WIP, or unknown?
2. Attribute before touching it (`checkout-kernel`: unattributed ⇒ leave + flag).
3. Reconcile — commit overlapping dirty paths path-explicit **then** merge, and
   resolve the conflict keeping **both** sides. Do not stash.
4. Verify on master: the row's AC probes, then `git merge-base --is-ancestor
   cursor-sdk/lane-{thread} master`.

Legacy copy-lands are reconciled by merging the lane afterwards — content is
already identical, so the merge is trivial and records the missing ancestry.

**Do not reach for `git_land` to land a lane branch.** `validate_land` /
`validate_integrate` compute `expected_branch = f"arc/{arc}"` and reject
`cursor-sdk/lane-*` outright (a:29587), which is what pushes seats into copy
shapes. On the **attended** shared checkout (this IDE), the ordinary path is:
commit overlapping dirty paths path-explicit, then `git merge` the lane branch;
on conflict keep both sides — never stash. Headless ULG (`cursor-sdk`, conductor
land legs) must not raw-`git merge` hub master; **land** is the actuator and
carries that dispatch's op id. `git_land` / `git_integrate` remain
`arc/<name>`-only (§ `git_*` MCP). Mint `arc/<slug>` from a lane only when
the operator names an arc land, then retire that extra ref — not the ordinary
lane-to-master path.

Ground: arc 9912 — R2 landed by `cherry-pick` and R3 by `git checkout lane --`,
which clobbered an uncommitted attended-in-flight block in
`conductor/SKILL.md` (recovered only because the diff had been read first) and
left both lanes carrying branch debt on shipped work.

## Branch ownership — a lane retires its own branch

`∀ Lane-B lane: mint(branch) ⇒ own(branch) until discharged`.

Everything above says commits are not human permission gates (on work_complete they are a required finishing act). Branches are different: a Lane-B
lane's branch is a **standing obligation**, because nothing else can retire it.
A proper merge discharges it by ancestry; a copy-land does not — that is the
defect above, not an inevitability, and it is why the branch outlives every
sweep unless its lane discharges it explicitly.

Two honest exits, both archive-backed (`refs/tags/archive/*`), neither
destructive:

| Exit | Declare | Verified by |
|---|---|---|
| Landed | `land_disposition: landed` | Content probe against `master` — assertion is not accepted |
| Discarded | `land_disposition: discard` + `land_reason:` | The recorded reason |
| Unlanded | `land_disposition: unlanded <tip>` | Branch kept (`do not hub-land` or exploratory) |

Omit the line while the branch carries commits master lacks: the branch stays
for a guarded land. GIW fast-forwards or clean-merges onto hub master only when
the packet contains a line-start `land: silent` and the hub tree can take the
merge. Without that token the branch stays and debt opens. With the token, a
dirty tree or a conflict still opens an attributed **branch debt**
(`cursor_sdk_branch_debts`) naming your thread, dispatch, and caller.
`do not hub-land` keeps the branch (declare `land_disposition: unlanded <tip>`).
Debt surfaces in `busy_status` / `lane_hygiene` and in the admit response at
this lane's *next* dispatch, escalates on the owning bus thread once aged, and
refuses that lane's Lane-B admit at the hard horizon.
Nothing is deleted on a timer — sweeping aged residue would destroy the
evidence and clear the owner, which is the failure this replaced.

Discharge anytime: `POST /api/v1/cursor/branch-discharge`
`{"branch": …, "verb": "landed"|"discard", "reason": …}`. Read standing:
`GET /cursor-sdk/branch-debt` or `lane_hygiene` in `manage busy_status`.
Full obligation text: `dispatch-report-discipline` § Branch discharge.

## What not to infer

- ¬ uncommitted code ⇒ broken deploy or dead listener
- ¬ must commit before re-dispatch
- ¬ git-tracked ⇒ canonical
- ¬ dirty `git status` ⇒ reload failed because of pending edits
- ¬ `git diff` on master ⇒ accurate task/session scope
- ¬ need `git stash` / clean-HEAD compare to diagnose a test or peer conflict

Use tree reads + Cortex + logs/events/live probes instead.

## Git diff reliability

On the live shared checkout, `git diff` is **not** a reliable task/session summary — uncommitted edits, recent commits, and older `HEAD` mix. Answer "what changed?" by reading files and Cortex provenance.

Never submit git diffs, unified patches, or `git diff` output to LLMs for handoffs, consults, reviews, implement packets, or dispatch context.

Provide whole files when bounded or relevant sections:

```text
fs(sandbox="workspaces", op="read", path="universal-llm-gateway/…")
fs(sandbox="workspaces", op="md_read", path="universal-llm-gateway/…", section="…")
```

`git_diff` MCP is for operator approval fingerprints on gated `git_*` flows (`include_full_diff=false` when only hashes are needed) — not for model context or master change-scope reconstruction.

Life/CDP catch-up is `fs(op="recent_commits")` (oneline subjects, no diffs) — not `git_log`, not a project index. Its HEAD and `authored_at` fields are a deprecated, lower-confidence timestamp fallback during migration; they never produce a validated-live claim. For “is the service running this commit?” use the dual-surface `fleet_liveness(code_ref=...)` query. `git_*` remains life-banned.

## Never dispatch "go read the commit yourself" to a CDP/Cowork seat

Ground: agent-bus:9887 (2026-09-02) — a `cdp/opus-5` review packet gave commit SHAs + prose and said "read the actual files/commits on disk," trusting the seat to fetch its own context. The Cowork sandbox's `fs` tool has no git awareness — it treats `.git/` as an ordinary directory. The seat pulled raw objects (`fs(op="read", binary=true, path=".../.git/objects/da/f6cb0f9…")`) and tried to manually zlib-inflate + parse git's commit/tree/blob framing in Python to reconstruct a diff. That is binary, content-addressed internal storage, not source content — reconstructing "what changed" from it by hand is orders of magnitude more expensive than a single file read, and the dispatch ran **100+ minutes** producing nothing before the operator caught it from the Cowork step log.

```text
dispatch(cdp ∨ any_frontier_seat, git_history_question) ∧ ¬confirmed(real_git_cli_in_sandbox)
  ⇒ inline(before/after file content ∨ rendered `git show`/`git diff` text) IN the prompt/packet
  ∧ ¬instruct("read the commit/file yourself") on unverified sandbox capability
∀ path ∈ .git/**: ¬give_to_model(raw_read ∨ fs_tool_path) — binary object storage, never source content
```

Same discipline as "never submit git diffs to LLMs" above, in the other direction: under-supplying context and trusting a frontier seat's tool loop to backfill it from git internals is a worse failure than over-supplying a diff — it can silently burn an unbounded amount of wall-clock and tokens with no forcing function to stop. Render the actual comparison (whole files, or `git show`/`git diff` output already converted to plain text) into the packet yourself; never leave "diff two commits" as homework for a sandboxed seat.

**"If available" is not confirmation.** Recurrence, same day, same arc
(agent-bus:9880 turns 18–24, ~30min after the incident above landed): a
REVIEW packet's `<mcp_capabilities>` block said "code-mount read access via
toys integration **if available**" and `<task_guidance>` said "re-derive
the diff … don't trust my summary." The dispatch (`cdp/fable-5.1-high`)
had no real git CLI either — it read `.git/objects/**` and manually
rebuilt both commits from loose objects into a **local scratch git repo**
before it could run `git diff`. It succeeded (unlike the 90+-minute
unproductive first incident) only because it happened to reconstruct
correctly, but the session still spent a material fraction of its ~75min
wall-clock on reconstruction the dispatcher could have rendered in
seconds. `¬confirmed(real_git_cli_in_sandbox)` is the **default** — a
conditional capability note ("if available") does not discharge it. Bind:

```
mcp_capabilities("code-mount … if available") ⇏ confirmed(real_git_cli_in_sandbox)
⇒ inline_the_comparison_anyway
```

**Recipe — render a comparison into a packet, every time, regardless of
claimed sandbox tools:**

```bash
# whole-file before/after (small-to-medium files):
git show <base-sha>:<path> > /tmp/before.txt
git show <head-sha>:<path> > /tmp/after.txt
# then paste both, or the unified diff already as plain text, into the packet:
git diff <base-sha> <head-sha> -- <path1> <path2> > /tmp/comparison.diff
```

Paste the file contents (or the diff's plain text) directly into
`<task_guidance>` or `<corpus>`. Do not paste a `workspaces://` pointer and
trust the receiving seat to resolve it into a real diff — resolve it
yourself first.

**`<mcp_capabilities>` needs a specific vocabulary, not a prose phrase.**
Ground: the same review above still hit this gap even after the packet
tried to name the capability — it said "code-mount read access via toys
integration," which the receiving seat correctly parsed as *some* file
access, then discovered (only by trying) permitted zero git commands. "Read
files at head" and "run git" are different capabilities and only one of
them can verify a refactor. State exactly one:

| Phrase | Means |
|---|---|
| `fs-read-only` | Seat can read individual file contents/paths. No shell, no git commands — even `git show`/`git log` will fail. Inline every comparison yourself (recipe above). |
| `fs-read + shell (git CLI unconfirmed)` | Seat may have a shell, but real git CLI in that sandbox is **not** verified — treat as `fs-read-only` for anything git-history-shaped; the seat may nest-dispatch to a git-capable seat for on-demand queries (see below) but should not be told to "read the commit yourself." |
| `fs-read + shell + git-cli-confirmed` | You (the packet author) have verified a real `git` binary and object db are reachable from that exact sandbox, this session. Rare — most CDP/Cowork sandboxes do not have this. |

**Nest-dispatch to a git-capable seat is a valid alternative to inlining
everything upfront** — Opus's REVIEW (agent-bus:9880) needed several
different git queries (`diff --stat`, `show --stat`, `log`, `merge-base`,
`merge-tree`, per-function `diff -u`) that would have been wasteful to
pre-render exhaustively; it nested a read-only recon dispatch to a seat with
a real worktree and got exactly what it needed in ~3 minutes. This
satisfies the "never reconstruct from raw objects" invariant just as well
as inlining — the model never touches `.git/**` either way. Known gap
(`friction #31958`, `service:cdp-ask`): a follow-up dispatch to the **same**
nested seat after it closes out is currently refused
(`seat.identity_unresolvable`) rather than re-minted — plan for **one**
nested recon per distinct question, not a reusable handle.

## Git CLI allowed only when

a named workflow defines commit/merge/release; staging a deliberate tracked-config/source
change for rebuild-persistence; **or** work-complete finishing (path-explicit commit of
session paths, no ask). Opportunistic branch/PR/cleanup git still waits for an operator
ask. Otherwise do not reach for git.

## Forward only

`forward_only`: never move a shared branch backward. Forbidden: `git reset` (any mode) on master or any shared/lane branch; `git checkout -B` / `git branch -f` / `git switch -C` onto an existing branch; `git push --force` / `--force-with-lease`; `git rebase` of pushed or landed commits; `git checkout origin/master -B master`. Fresh worktrees branch from the local tip (`git checkout -b <new> master` or `git worktree add -b <new> <path> master`); never re-point master to origin. Local and origin diverge ⇒ stop and report DRIFT; recover dropped work only by forward merge or cherry-pick onto the current tip. Kaywan 2026-10-08/09: we always go forward.

| Forbidden | Required |
|---|---|
| `git reset` (any mode) on master or a shared/lane branch; `checkout -B` / `branch -f` / `switch -C` onto an existing branch; `push --force` / `--force-with-lease`; rebase of pushed or landed commits; `checkout origin/master -B master` | `git checkout -b <new> master` (or `worktree add -b <new> <path> master`) from the local tip; local ≠ origin ⇒ stop, report DRIFT; recover by merge or cherry-pick |

Specimen: GIW dispatch ebda76fee569-229874b7 (lane-16053, 2026-10-08 22:43 PT) ran `git checkout master || git checkout origin/master -B master` from its worktree and dropped 33 unpushed commits from hub master incl. seal 53f24125 (15851#169/#170). Shared SoT: this section (§ Forward only).

## Cursor IDE seat scope (folded from `commit-and-git-scope`)

`seat ∈ Cursor_IDE ⇒ ¬use(git_* MCP tools ∨ raw git CLI)` in normal work. Those are for headless seats when the operator directs them.

| Bad (Cursor IDE) | Good |
|---|---|
| `git stash` / `git checkout -- <file>` to inspect/revert | read traceback; editor undo / revert UI |
| `git stash` to A/B vs clean HEAD | read the tree; sole shared `master` |
| `git_commit` / `git_land` mid-session | operator-attended apply; work-complete finishing commit of session paths without asking; opportunistic/unrelated commits only if asked |
| `git checkout cursor-sdk/lane-N -- <paths>` / `cherry-pick` to land a lane | `git merge cursor-sdk/lane-N` (§ Land = merge, never copy) |

`∀ seat: ¬{git checkout -- ., git checkout -- <dir>, git reset --hard, git clean -fd, git stash,
git checkout <branch> -- <paths>(as_land)}`.
No-force: `¬push --force` / `--force-with-lease` and `¬history_rewrite` on shared branches — no operator exception (Kaywan 2026-10-09); full rule: § Forward only above.

**Anti-pattern — "uncommitted" as a risk trigger.** Hearing "uncommitted" / "dirty working tree" is NOT a durability signal — on-disk is already real/durable/done. Do NOT reach for `git_status` / `git_diff` / `git_*` to "check working-tree state" on that basis. Read this skill FIRST whenever git state is mentioned, before touching any git tool.

## Work-complete finishing (last)

Default: land → path-explicit commit of session paths → recycle serving processes.
`work_complete` ∉ L(x) without quoted commit + recycle payloads.
"Only commit when requested" = no opportunistic or unrelated commits; not a veto of this section.

## Shared checkout — relocated tables

Moved from `shared-checkout-worktree_ulg.mdc`.

| Forbidden | Required |
|---|---|
| `git checkout` / `switch` onto a side branch on the shared tree | `git worktree add [-b <branch>] <path> <start>`; work there |
| Stash to free the shared tip | Leave peer dirt; worktree isolates |
| `git push` / `gh pr create` / ask to open a PR | Local `@sha` + diffstat; land when told |

| Bad | Good |
|---|---|
| Switch shared tip to `fix/…`, amend, switch back | Worktree from `master`; merge back |
| Push / PR because a brief said "submit for review" | Local branch + diff; wait for land |

`checkout-kernel_ulg` · `local-maintainer-no-remote_ulg` · specimen a:37149.

## Restart drain — relocated table

Moved from `restart-drain-discipline_ulg.mdc`. The rule keeps the invariant and the forbidden acts; this table is the paired required column.

| Forbidden | Required |
|---|---|
| `pkill` / `kill` / `docker stop` for lifecycle | `manage(action="sync_restart"|"restart"|"stop")` — drain-gated chokepoint |
| Poll `wait_healthy` in-window while holding the write lease (never converges) | Arm, **exit**, probe on a later turn; IDE waits in background |
| Claim `live` from a commit, an import, or `status=deferred` | Process start after served-file **and** env mtime, or a live probe of the changed surface |
| Report exact `live@<sha>` when served dirt was loaded | Report `live` + tree state; `live@<sha>` needs path-explicit commit **before** restart |
| Hold graph stamps / todo close for `live@sha` | Close once ACs met and ordinary `live` proven (or `liveness n/a`) |
| Recycle-as-finished while session paths uncommitted | Commit session paths, **then** recycle; quote both payloads |

GIW park detail (from `restart-drain-discipline_ulg.mdc`): `manage(sync_restart|restart|stop, park_live=true)` cancels the bridge run (row terminal cancelled + park_*), the drain converges, and GIW auto-resumes the row as a `resume_of` child after restart (inherited execution_id/thread). Discriminator: interruption destroy-set. Attach handles reconnect (`mcp`, `cdp_ask`, `stargate`, `gateway`, …); only GIW holds an in-progress durable write. Recycling `mcp`/`cdp_ask` drops attach, not the CSE (`chat_url`) or the IDE chat.

Stamp after recycle+proof when the stamp cites that commit. Proof fields: services · `live|live@sha|not_live|drain_pending` · commit SHA · `restart_intent_id` or process start UTC · path probe. Satellites: same via their deploy script. Gateway GPU pre-check: `/run/nvidia-persistenced/socket` present before any gateway stop/restart; a missing or uncheckable socket withholds the gateway stop (not a busy-skip). Both per `runbook:restart-drain` (Kaywan 2026-10-08). `decision:go-live-proof-loop`.

## Related skills

- `architecture-invariants` — `[universal:git-posture]` one-liner in handoff Block 2
- `shared-checkout-housekeeping` — parallel dirty/WIP on sole shared `master` is baseline noise, not disposable; closeout dual-channel deviations surface census without false partial (friction a:25030)
- Former `commit-and-git-scope` — **merged here** 2026-07-11 (`todo:skill-pool-dedupe`)
- Former `lead-agent-git-integration` — **retired** 2026-07-15; `git_*` MCP discipline lives in this skill
