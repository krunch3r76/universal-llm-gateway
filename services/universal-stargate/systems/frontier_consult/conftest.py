"""Determinism fixtures for implement_admission + frontier_consult tests."""

from __future__ import annotations

import os
from collections.abc import Iterator
from pathlib import Path

# a:43747 F-J: import-time GIW registry relay pin (EVENTS_INGEST_SOCK pattern).
_GIW_PYTEST_INERT_URL = os.environ.get("_GIW_PYTEST_INERT_URL", "http://127.0.0.1:9")
if os.environ.get("GIW_REGISTRY_RELAY_ALLOW_LIVE") != "1":
    os.environ.setdefault("GIW_REGISTRY_RELAY_MODE", "pytest_inert")
    os.environ.setdefault("GIT_INTEGRATION_WORKER_URL", _GIW_PYTEST_INERT_URL)

from unittest.mock import AsyncMock, create_autospec  # noqa: E402

import pytest  # noqa: E402

from systems.frontier_consult.skill_suggest_dispatch_config import (  # noqa: E402
    SkillSuggestDispatchConfig,
)


def offline_skill_suggest_dispatch_config(
    **overrides: float,
) -> SkillSuggestDispatchConfig:
    base = {
        "idle_timeout_seconds": 120.0,
        "ack_window_seconds": 3.0,
        "idle_poll_interval_seconds": 0.01,
        "cortex_timeout_seconds": 30.0,
        "mcp_relay_timeout_seconds": 330.0,
        "agent_bus_wait_chunk_seconds": 60.0,
        "agent_bus_client_timeout_seconds": 70.0,
        "agent_bus_max_wait_seconds": 60.0,
        "worker_probe_timeout_seconds": 10.0,
        "worker_dispatch_http_timeout_seconds": 10.0,
        "wait_retry_backoff_seconds": 1.0,
        "worker_outer_timeout_seconds": 1920.0,
    }
    base.update(overrides)
    return SkillSuggestDispatchConfig(**base)


def dispatch_cursor_sdk_generate_mock(**kwargs: object) -> AsyncMock:
    from systems.frontier_consult.cursor_sdk_generate import (
        dispatch_cursor_sdk_generate,
    )

    kwargs.pop("autospec", None)
    return create_autospec(dispatch_cursor_sdk_generate, **kwargs)


def prepare_cursor_sdk_generate_mock(**kwargs: object) -> AsyncMock:
    from systems.frontier_consult.cursor_sdk_generate_prepare import (
        prepare_cursor_sdk_generate,
    )

    kwargs.pop("autospec", None)
    return create_autospec(prepare_cursor_sdk_generate, **kwargs)


@pytest.fixture(autouse=True)
def _stub_skill_suggest_dispatch_config(monkeypatch: pytest.MonkeyPatch) -> None:
    cfg = offline_skill_suggest_dispatch_config()
    monkeypatch.setattr(
        "systems.frontier_consult.skill_suggest_dispatch._dispatch_config",
        lambda: cfg,
    )


@pytest.fixture(autouse=True)
def _reset_drift_gate_state():
    from implement_admission.drift_gates import clear_gate_state_cache

    saved = {k: v for k, v in os.environ.items() if k.startswith("UA_DRIFT_GATE_")}
    for k in saved:
        os.environ.pop(k, None)
    clear_gate_state_cache()
    try:
        yield
    finally:
        for k in list(os.environ):
            if k.startswith("UA_DRIFT_GATE_"):
                os.environ.pop(k, None)
        os.environ.update(saved)
        clear_gate_state_cache()


_LIVE_BUS_BLOCKED = (
    "Live agent-bus HTTP blocked in tests; mock "
    "cdp_generate_worker.make_async_client or post_cdp_turn"
)


_LIVE_EVENTS_QUERY_BLOCKED = (
    "Live events-query socket blocked in tests; mock query_event_service "
    "or the helper that calls it"
)

_LIVE_CORTEX_API_BLOCKED = (
    "Live cortex-api dispatch (sidecar and other writes) blocked in tests; "
    "mock cx_async or write_cdp_harvest_sidecar"
)


# Events-query and cortex-api blocks apply to these test files only. Other
# files in this directory (test_cdp_generate_attest.py,
# test_cdp_generate_reconcile.py) still reach those services and are deferred.
_LIVE_SERVICE_GUARD_FILES = frozenset(
    {
        "test_cdp_generate.py",
        "test_cdp_leg_status_route.py",
        "test_cdp_onbehalf_paste_lane.py",
    }
)


class LiveBusGuard:
    """Records and refuses un-mocked live-service client opens.

    Defaults to the ``cdp_generate_worker`` agent-bus HTTP client; the same
    guard also fronts the events-query socket and cortex-api dispatch.
    """

    def __init__(self, message: str = _LIVE_BUS_BLOCKED) -> None:
        self.message = message
        self.attempts: list[str] = []

    def refuse(self, *args: object, **_kwargs: object) -> None:
        """Stand-in for ``make_async_client``: record the target, fail the test.

        ``pytest.fail`` raises a ``BaseException`` subclass, so the worker's
        ``except Exception`` handlers cannot turn the block into a quiet
        transport-error outcome.
        """
        self.attempts.append(str(args[0]) if args else "<no url>")
        pytest.fail(self.message, pytrace=False)

    def verify(self) -> None:
        """Fail when an attempt was recorded (covers swallowed call-time failures)."""
        if self.attempts:
            pytest.fail(f"{self.message} (attempted: {self.attempts})", pytrace=False)


@pytest.fixture(autouse=True)
def _block_live_agent_bus_http(
    monkeypatch: pytest.MonkeyPatch,
) -> Iterator[LiveBusGuard]:
    """Block live agent-bus HTTP unless the test mocks ``make_async_client``.

    An un-mocked call fails the test at the call site, and again at teardown if
    something swallowed the first failure (for example an unawaited task).
    """
    from systems.frontier_consult import cdp_generate_worker as cdp_worker

    guard = LiveBusGuard()
    monkeypatch.setattr(cdp_worker, "make_async_client", guard.refuse)
    yield guard
    guard.verify()


@pytest.fixture(autouse=True)
def _block_live_events_query(
    monkeypatch: pytest.MonkeyPatch,
    request: pytest.FixtureRequest,
) -> Iterator[LiveBusGuard]:
    """Block the events-query socket (``event_store.query_client`` transports).

    ``query_event_service`` swallows ``Exception``; ``pytest.fail`` is a
    ``BaseException`` so an un-mocked read still fails the test.
    """
    from event_store import query_client

    guard = LiveBusGuard(_LIVE_EVENTS_QUERY_BLOCKED)
    if request.node.path.name not in _LIVE_SERVICE_GUARD_FILES:
        yield guard
        return
    monkeypatch.setattr(query_client, "make_sync_client", guard.refuse)
    monkeypatch.setattr(query_client, "make_async_client", guard.refuse)
    yield guard
    guard.verify()


@pytest.fixture(autouse=True)
def _block_live_cortex_api_writes(
    monkeypatch: pytest.MonkeyPatch,
    request: pytest.FixtureRequest,
) -> Iterator[LiveBusGuard]:
    """Block cortex-api ``/dispatch`` relays (``thread_sidecar_write`` and peers).

    Tests that need a result patch ``cx_async`` or the caller; that patch
    replaces this guard for the test.
    """
    from systems.pipeline.core.handlers.thread_persistence import events

    guard = LiveBusGuard(_LIVE_CORTEX_API_BLOCKED)
    if request.node.path.name not in _LIVE_SERVICE_GUARD_FILES:
        yield guard
        return
    monkeypatch.setattr(events, "cx_async", guard.refuse)
    yield guard
    guard.verify()


@pytest.fixture(autouse=True)
def _stub_team_dispatch_admit_pipeline(monkeypatch: pytest.MonkeyPatch) -> None:
    from pipelines.team_dispatch_admit.v1.handlers.test_handlers import (
        run_team_dispatch_admit_for_route_tests,
    )

    monkeypatch.setattr(
        "systems.frontier_consult.team_dispatch_admit_client.run_team_dispatch_admit",
        run_team_dispatch_admit_for_route_tests,
    )


@pytest.fixture(autouse=True)
def house_watch_dir(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    from implement_admission.house_testing import isolate_watch_dir

    return isolate_watch_dir(monkeypatch, tmp_path)


@pytest.fixture
def pinned_cdp_roles(monkeypatch: pytest.MonkeyPatch):
    from implement_admission.house_testing import pin_cdp_roles

    return pin_cdp_roles(monkeypatch)


@pytest.fixture
def admit_other_cursor_models(monkeypatch: pytest.MonkeyPatch) -> None:
    """Rule B: widen the pair allowlist for pool-fence / other-models tests."""
    import cursor_capabilities.cursor_capabilities as cap_mod

    monkeypatch.setattr(
        cap_mod,
        "CURSOR_SDK_ADMITTED_MODELS",
        frozenset(
            {
                "composer-2.5",
                "grok-4.7",
                "claude-sonnet-5",
                "claude-fable-5",
                "claude-fable-5-1",
                "gpt-5.6-terra",
                "gpt-5.6-luna",
                "muse-wonder-1.0",
                "gemini-4-argon",
            }
        ),
    )
