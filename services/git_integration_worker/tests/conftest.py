"""Pytest configuration for git-integration-worker tests."""

from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

import pytest

from services.git_integration_worker.tests.events_sink_hermetic import (
    LIVE_EVENTS_INGEST_SOCK,
)

# Before GIW (and transitive libs) resolve ingest at import time, stay off live UDS.
_ORIGINAL_EVENTS_INGEST_SOCK = os.environ.get(
    "EVENTS_INGEST_SOCK", LIVE_EVENTS_INGEST_SOCK
)
_PIN_DIR = tempfile.mkdtemp(prefix="giw-pytest-events-ingest-")
_GIW_PYTEST_EVENTS_SOCK = os.path.join(_PIN_DIR, "e.sock")
os.environ["EVENTS_INGEST_SOCK"] = _GIW_PYTEST_EVENTS_SOCK

from services.git_integration_worker.cursor_sdk_capture_binding import (  # noqa: E402
    CaptureBinding,
)
from services.git_integration_worker.cursor_sdk_dispatch_context import (  # noqa: E402
    SdkDispatchContext,
)
from services.git_integration_worker.tests.cursor_bus_hermetic import (  # noqa: E402
    install_cursor_bus_hermetic,
    skip_cursor_bus_hermetic_for_node,
)
from services.git_integration_worker.tests.events_sink_hermetic import (  # noqa: E402
    install_events_sink_hermetic,
    live_connect_attempts,
)

_REPO_ROOT = Path(__file__).resolve().parents[3]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from services.git_integration_worker.tests.skill_tree_test_bootstrap import (  # noqa: E402
    maybe_materialize_skill_trees_for_pytest,
)

# Before any test imports ``get_skill_catalog()``, mirror hub gitignored skill SOTs
# into git-clean worktrees (land gate / detached digest trees). Hook: conftest import.
maybe_materialize_skill_trees_for_pytest(_REPO_ROOT)


def _ctx(
    hub: Path,
    *,
    dispatch_id: str,
    thread_id: str,
    dispatch_workspace: Path | None = None,
    binding: CaptureBinding | None = None,
    contract: str = "consult",
) -> SdkDispatchContext:
    """Build an SdkDispatchContext for route tests without touching the filesystem.

    Defaults to a hub Lane-A binding whose write tree, receipt tree and mount
    root are all ``hub`` — the shape the large majority of route tests assume.
    Pass ``binding`` explicitly for Lane-B or satellite cases.
    """
    resolved = hub.resolve()
    return SdkDispatchContext(
        dispatch_id=dispatch_id,
        thread_id=thread_id,
        handoff_contract=contract,
        hub=hub,
        dispatch_workspace=dispatch_workspace
        if dispatch_workspace is not None
        else hub,
        capture_binding=binding
        or CaptureBinding(
            lane="A",
            write_tree=resolved,
            receipt_tree=resolved,
            mount_root=resolved,
            repo_roots=(resolved,),
        ),
    )


@pytest.fixture(autouse=True)
def _cursor_card_probed_at_for_admit_tests(monkeypatch: pytest.MonkeyPatch) -> None:
    """Stamp ``probed_at`` on card entries so admit-path tests stay hermetic."""
    from dataclasses import replace

    import cursor_capabilities
    import cursor_capabilities.cursor_capabilities as cap_mod

    stamped: dict[str, cap_mod.ModelCapability] = {}
    for model_id, cap in cap_mod.CURSOR_MODEL_CAPABILITIES.items():
        if cap.probed_at is not None:
            stamped[model_id] = cap
        else:
            stamped[model_id] = replace(cap, probed_at="test-probe-stamp")
    monkeypatch.setattr(cap_mod, "CURSOR_MODEL_CAPABILITIES", stamped)
    monkeypatch.setattr(cursor_capabilities, "CURSOR_MODEL_CAPABILITIES", stamped)


@pytest.fixture(autouse=True)
def _events_sink_default_off_live(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> str:
    """Block live event-ingest UDS; redirect publishes to a per-test tmp socket."""
    isolated = install_events_sink_hermetic(
        monkeypatch,
        tmp_path,
        original_events_ingest_sock=_ORIGINAL_EVENTS_INGEST_SOCK,
    )
    yield isolated
    if live_connect_attempts:
        pytest.fail(
            "blocked live event-ingest connect(s): "
            + ", ".join(live_connect_attempts)
        )


@pytest.fixture(autouse=True)
def _cursor_bus_default_is_test_double(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Block live agent-bus posts from ``client or CursorBusClient()`` defaults."""
    if skip_cursor_bus_hermetic_for_node(request.node.nodeid):
        return
    install_cursor_bus_hermetic(monkeypatch)


@pytest.fixture(autouse=True)
def _clear_dispatch_ledger_nested_cache() -> None:
    from bus_watch.ide_budget import clear_first_line_matches_cache

    from services.git_integration_worker.cursor_dispatch_ledger import (
        clear_nested_children_cache,
    )

    clear_nested_children_cache()
    clear_first_line_matches_cache()
    yield
    clear_nested_children_cache()
    clear_first_line_matches_cache()


@pytest.fixture(autouse=True)
def _giw_confinement_hermetic_shim(
    monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest
) -> None:
    """Default tests bypass live confinement; harness module opts in via marker."""
    if request.node.get_closest_marker("confinement_harness"):
        return
    from pathlib import Path

    from services.git_integration_worker.confinement import admission as adm

    def _identity_tail(tail: list[str], *, dispatch_id: str | None = None):
        report = Path(tempfile.mkstemp(suffix=".json")[1])
        return tail, Path(report)

    import subprocess as _subprocess

    def _noop_probe(**_: object) -> None:
        return None

    def _direct_run(tail, **kwargs):
        env = kwargs.get("env")
        if env is None:
            # land-gate tails carry env via ``/usr/bin/env`` assignments; unwrap.
            if tail and tail[0] == "/usr/bin/env":
                i = 1
                env_dict = __import__("os").environ.copy()
                while i < len(tail) and "=" in tail[i]:
                    key, _, val = tail[i].partition("=")
                    env_dict[key] = val
                    i += 1
                tail = tail[i:]
            else:
                env_dict = __import__("os").environ.copy()
        else:
            env_dict = env
        return _subprocess.run(
            tail,
            cwd=kwargs.get("cwd"),
            capture_output=kwargs.get("capture_output", False),
            text=kwargs.get("text", False),
            timeout=kwargs.get("timeout"),
            check=False,
            env=env_dict,
        )

    monkeypatch.setattr(adm, "ensure_confinement_probe", _noop_probe)
    monkeypatch.setattr(adm, "confined_bridge_command", _identity_tail)
    monkeypatch.setattr(adm, "attest_confinement_spawn", lambda *a, **k: (0, 1))
    monkeypatch.setattr(adm, "confined_subprocess_run", _direct_run)
    import services.git_integration_worker.giw_land_pytest as land_pytest

    monkeypatch.setattr(land_pytest, "ensure_confinement_probe", _noop_probe)
    monkeypatch.setattr(land_pytest, "confined_subprocess_run", _direct_run)


@pytest.fixture(autouse=True)
def house_watch_dir(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    from implement_admission.house_testing import isolate_watch_dir

    return isolate_watch_dir(monkeypatch, tmp_path)


@pytest.fixture
def pinned_cdp_roles(monkeypatch: pytest.MonkeyPatch):
    from implement_admission.house_testing import pin_cdp_roles

    return pin_cdp_roles(monkeypatch)
