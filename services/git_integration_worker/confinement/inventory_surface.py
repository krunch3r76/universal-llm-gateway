"""Exec inventory rows from design SoT § Surface map (P1) — acceptance 6."""

from __future__ import annotations

import re
from pathlib import Path

# Empty allowlist unless a row quotes the git exception (none in SoT @547409fa).
ALLOWLIST: frozenset[str] = frozenset()

# Glob patterns expanded at test time.
INVENTORY_GLOBS: tuple[str, ...] = (
    "cursor_sdk_branch_*.py",
    "relay/closeout_*.py",
)

# Representative routed modules (design table); globs expand to complete the 48.
ROUTED_MODULE_MARKERS: frozenset[str] = frozenset(
    {
        "cursor_sdk_bridge_launch.py",
        "giw_land_pytest.py",
        "giw_suite_digest_gate.py",
        "giw_f821_gate.py",
        "cursor_sdk_closeout/lint_verification.py",
        "cursor_sdk_lane_b_commit.py",
        "cursor_sdk_git_head.py",
        "cursor_sdk_hub_land_scope.py",
        "cursor_sdk_worktree.py",
        "cursor_sdk_worktree_lock.py",
        "cursor_sdk_worktree_gc.py",
        "cursor_sdk_worktree_prune.py",
        "cursor_sdk_worktree_release.py",
        "cursor_sdk_worktree_reconcile.py",
        "cursor_sdk_worktree_remint.py",
        "cursor_sdk_land_dirty.py",
        "cursor_sdk_revert.py",
        "cursor_sdk_polarity.py",
        "cursor_sdk_lane_refresh.py",
        "cursor_sdk_nested_witness.py",
        "cursor_sdk_repo_precedence.py",
        "cursor_sdk_manifest/change_set_reconcile.py",
        "cursor_sdk_deliverables_expected.py",
        "cursor_sdk_capture_status.py",
        "cursor_sdk_closeout/sdk_git_snapshot.py",
        "cursor_sdk_closeout/worktree_baseline.py",
        "cursor_sdk_closeout/conductor_hop_progress.py",
        "cursor_sdk_test_observation.py",
        "lane_b_sweeper.py",
        "lane_b_git_hook_install.py",
        "lane_b_pre_push_hook.py",
        "lane_b_reference_transaction_hook.py",
        "routes/integrate.py",
        "master_review_owed.py",
        "relay/propagation_probe.py",
        "relay/propagation_served_binding_drift.py",
        "cursor_dispatch_read.py",
        "cursor_sdk_ambient.py",
        "app.py",
    }
)

_EXEC_PATTERN = re.compile(
    r"\b(subprocess\.run|subprocess\.Popen|os\.exec|os\.spawn|os\.system|"
    r"asyncio\.create_subprocess|pty\.spawn)\s*\("
)


def giw_package_root() -> Path:
    return Path(__file__).resolve().parents[1]


def production_py_files() -> list[Path]:
    root = giw_package_root()
    return sorted(
        p
        for p in root.rglob("*.py")
        if "tests" not in p.parts and "confinement" not in p.parts
    )


def expand_inventory_globs() -> set[str]:
    root = giw_package_root()
    found: set[str] = set()
    for pattern in INVENTORY_GLOBS:
        for path in root.glob(pattern):
            if path.is_file():
                found.add(path.relative_to(root).as_posix())
    return found


def modules_with_exec_calls() -> set[str]:
    root = giw_package_root()
    hits: set[str] = set()
    for path in production_py_files():
        rel = path.relative_to(root).as_posix()
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        if _EXEC_PATTERN.search(text):
            hits.add(rel)
    return hits


def routed_inventory_closure() -> set[str]:
    expanded = expand_inventory_globs()
    routed = {m for m in ROUTED_MODULE_MARKERS}
    routed |= expanded
    return routed
