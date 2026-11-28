"""Service-owned checkout exec confinement for git-integration-worker."""

from services.git_integration_worker.confinement.admission import (
    ConfinementUnavailable,
    attest_confinement_spawn,
    build_confined_argv,
    ensure_confinement_probe,
    giw_install_root,
    resolve_helper_executable,
    strip_checkout_env_keys,
    tail_with_worktree_env,
)

__all__ = [
    "ConfinementUnavailable",
    "attest_confinement_spawn",
    "build_confined_argv",
    "ensure_confinement_probe",
    "giw_install_root",
    "resolve_helper_executable",
    "strip_checkout_env_keys",
    "tail_with_worktree_env",
]
