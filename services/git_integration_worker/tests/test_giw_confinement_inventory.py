"""Acceptance 6 — exec inventory stays routed; allowlist empty."""

from __future__ import annotations

from services.git_integration_worker.confinement.inventory_surface import (
    ALLOWLIST,
    ROUTED_MODULE_MARKERS,
    expand_inventory_globs,
    modules_with_exec_calls,
    routed_inventory_closure,
)


def test_allowlist_empty() -> None:
    assert ALLOWLIST == frozenset()


def test_inventory_globs_expand() -> None:
    expanded = expand_inventory_globs()
    assert any(p.startswith("cursor_sdk_branch_") for p in expanded)
    assert any(p.startswith("relay/closeout_") for p in expanded)


def test_routed_closure_covers_exec_modules() -> None:
    exec_mods = modules_with_exec_calls()
    routed = routed_inventory_closure()
    # Surface-map rows + globs must cover every production exec site.
    missing = sorted(
        m
        for m in exec_mods
        if m not in routed
        and not any(
            m.startswith("cursor_sdk_branch_") or m.startswith("relay/closeout_")
            for _ in [0]
        )
    )
    # Known Tier-E / non-spawn modules may appear in grep without being inventory exec.
    _tier_e_ok = {
        "cursor_sdk_bridge_stderr.py",
        "fault_dump.py",
    }
    missing = [m for m in missing if m not in _tier_e_ok]
    assert not missing, f"checkout exec outside routed inventory: {missing}"


def test_routed_markers_present_on_disk() -> None:
    from services.git_integration_worker.confinement.inventory_surface import (
        giw_package_root,
    )

    root = giw_package_root()
    for rel in ROUTED_MODULE_MARKERS:
        assert (root / rel).is_file(), rel
