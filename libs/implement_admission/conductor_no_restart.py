"""No-restart sentence pasted into conductor packets and nested prompts.

Friction a:37762: a nested seat cannot see cross-lane busy state. Lane B may
sync_restart restart_owed slugs only after its own land on hub master.
"""

from __future__ import annotations

NO_RESTART_LINE = (
    "No manage restart, sync_restart, stop, start, rebuild, propagate, or force "
    "from an unmerged Lane B worktree (never force=true): a restart from an "
    "unmerged worktree kills cross-lane work this seat cannot see. After this "
    "dispatch has landed its own change on hub master, it may run non-forced "
    "(drain-gated) manage sync_restart on exactly the services named in "
    "restart_owed: for that land, then wait_healthy and report; if sync_restart "
    "is busy-deferred or refused, do not retry with force—record under "
    "propagation_residue and stop."
)

NESTED_PROMPT_RULE = (
    "Every nested implement and land prompt you author must include this "
    f"line verbatim: {NO_RESTART_LINE}"
)

G7_RESTART_OWED_RULE = (
    "G7 land closeout must copy the lines of "
    "tmp/reviews/land-receipts/<after_sha>.md in the hub checkout, or the "
    "`restart_owed_block` from git_land, verbatim. A block that reads "
    "unavailable is copied as it stands and is not recomputed. If neither "
    "exists, call implement_admission.restart_owed.restart_owed_for_range"
    "(repo, before_sha, after_sha) using master_before_sha and "
    "master_after_sha from that same git_land envelope when both fields are "
    "present; otherwise use the before and after SHAs of the same hub master "
    "move (the Updating line of that merge, or rev-parse of refs/heads/master "
    "immediately before and after that command). If you do not have both SHAs "
    "from that same move, write `restart_owed: unavailable (missing_shas)` "
    "and stop. If the helper raises, write "
    "`restart_owed: unavailable (<exception class name>)` and stop. "
    "Do not assemble a path list. Before hub master land, follow the "
    "no-restart line above (no manage lifecycle from an unmerged worktree). "
    "After G7 land on hub master, the land seat may non-forced sync_restart "
    "the slugs named in restart_owed: per that same line."
)
