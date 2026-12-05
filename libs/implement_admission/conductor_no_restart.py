"""No-restart sentence pasted into conductor packets and nested prompts.

Friction a:37762: a nested seat cannot see cross-lane busy state. Lane B may
sync_restart restart_owed slugs only after its own land on hub master.
"""

from __future__ import annotations

NO_RESTART_LINE = (
    "Never manage stop, start, rebuild, propagate, or force (never force=true), "
    "and never any manage restart from an unmerged Lane B worktree—cross-lane "
    "work this seat cannot see. After this dispatch has landed its own change on "
    "hub master, it may run non-forced (drain-gated) manage sync_restart on "
    "exactly the services named in restart_owed: for that land, then report; "
    "busy-deferred or refused sync_restart is recorded under propagation_residue "
    "with no force retry. When sync_restart targets the service hosting this "
    "dispatch (e.g. git_integration_worker), arm the drain-gated call, report "
    "the returned restart_intent_id, and exit without polling wait_healthy "
    "in-turn. When the commission explicitly names a no-cache MCP image rebuild, "
    "the dispatch may run scripts/sync-and-restart-mcp.sh --no-cache once from "
    "the hub checkout on master (not from an unmerged worktree), then report the "
    "script result and the new mcp code_version; no other rebuild, script, or "
    "force. That script path is not manage drain-gated—run only when the "
    "commission names it, and report in-flight MCP work (another "
    "sync-and-restart-mcp holder or gate refusal for sync_in_progress) before "
    "running it."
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
