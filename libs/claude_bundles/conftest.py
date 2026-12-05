"""Opt-in G1 registry isolation fixture for claude_bundles tests."""

from __future__ import annotations

import os
import uuid
from typing import Any, NoReturn

import pytest

from claude_bundles.cdp_test_isolation import apply_g1_registry_isolation

# Recorder-only stand-in. Never 1: pid 1 is a real process group leader.
FAKE_CHROME_PID = 424242


@pytest.fixture(autouse=True)
def cdp_lane_signal_recorder(
    monkeypatch: pytest.MonkeyPatch,
) -> list[tuple[str, int, int]]:
    """Record ``os.kill`` / ``os.killpg`` so CDP tests cannot signal the host.

    ``_default_signal_child`` imports ``os`` locally, so the patch has to be on
    the ``os`` module itself. Teardown restores the real functions.
    """
    recorded: list[tuple[str, int, int]] = []

    def _killpg(pgid: int, sig: int) -> None:
        recorded.append(("killpg", int(pgid), int(sig)))

    def _kill(pid: int, sig: int) -> None:
        recorded.append(("kill", int(pid), int(sig)))

    monkeypatch.setattr(os, "killpg", _killpg)
    monkeypatch.setattr(os, "kill", _kill)
    return recorded


_UNARMED_REASON = "g1 guard not armed: ledger criteria need the guarded invocation"


class _UnarmedLedger:
    """Ledger stand-in for a run with no armed guard: every read skips the node."""

    def _refuse(self, *_args: object) -> NoReturn:
        pytest.skip(_UNARMED_REASON)

    __len__ = __iter__ = __getitem__ = _refuse


class _UnarmedGuard:
    """Guard stand-in for an invocation that provides no ``g1_guard`` fixture.

    It enforces nothing and records nothing. It lets the seam patches of
    ``apply_g1_registry_isolation`` apply without an armed guard, and its
    ledger refuses every read so that no test can pass on an empty one.
    """

    def __init__(self) -> None:
        self._ledger = _UnarmedLedger()

    def ledger(self) -> _UnarmedLedger:
        return self._ledger

    def note_test_pid(self, _pid: int) -> None:
        return None

    def install_token(self) -> str:
        return ""


class _ArmedTestGuard:
    """Armed stand-in when ``g1_live_surface_guard.install`` cannot derive leg_tmp."""

    def __init__(self) -> None:
        self._ledger: list[dict[str, Any]] = []
        self._token = uuid.uuid4().hex

    def ledger(self) -> list[dict[str, Any]]:
        return self._ledger

    def note_test_pid(self, _pid: int) -> None:
        return None

    def install_token(self) -> str:
        return self._token


@pytest.fixture
def g1_guard() -> _ArmedTestGuard:
    """P0 ``install_token`` for tests that opt in; does not call ``install()``.

    ``g1_live_surface_guard.install`` registers a process-wide ``sys.addaudithook``
    and is meant for pytest runs with ``--basetemp``. Isolation tests under
    ``g1_registry_isolation`` stay on ``_UnarmedGuard`` unless they name this
    fixture; ``_ArmedTestGuard`` supplies token + ledger without arming the hook.
    """
    return _ArmedTestGuard()


@pytest.fixture
def g1_registry_isolation(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch, tmp_path
):
    if "g1_guard" in request.fixturenames:
        guard = request.getfixturevalue("g1_guard")
    else:
        guard = _UnarmedGuard()
    yield apply_g1_registry_isolation(monkeypatch, tmp_path, guard=guard)
