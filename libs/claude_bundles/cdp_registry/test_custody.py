"""Acceptance tests for P-C C0 custody decision (packet §4 C1–C3)."""

from __future__ import annotations

import copy
import threading
from pathlib import Path
from typing import Any

import pytest

from claude_bundles import cdp_registry_store as store
from claude_bundles.cdp_registry.custody import CustodyDecision, custody_decision


def _custody(**overrides: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "schema": 1,
        "registration_id": "r-1",
        "job_authority": "job_authority",
        "job_id": "job-1",
        "owner_binding_id": "bind-1",
        "owner_ref": "owner-ref",
        "owner_epoch": 1,
        "proof_digest": None,
        "admission_op_id": None,
        "request_fingerprint": None,
        "custody_state": "owned",
    }
    base.update(overrides)
    return base


def _row(**overrides: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "registration_id": "r-1",
        "chrome_pid": 4242,
        "root_starttime_ticks": 9001,
    }
    base.update(overrides)
    return base


def _decide(row: dict[str, Any]) -> CustodyDecision:
    before = copy.deepcopy(row)
    out = custody_decision(row)
    assert row == before
    return out


@pytest.mark.parametrize(
    ("row", "expected"),
    [
        # Rule 1 — schema / epoch / digest / foreign id / unknown state / readiness
        (
            _row(custody=_custody(schema=0)),
            (True, "state_unreadable", "r-1"),
        ),
        (
            _row(custody=_custody(schema=2)),
            (True, "state_unreadable", "r-1"),
        ),
        (
            _row(custody=_custody(schema="1")),
            (True, "state_unreadable", "r-1"),
        ),
        (
            _row(custody=_custody(owner_epoch=True)),
            (True, "state_unreadable", "r-1"),
        ),
        (
            _row(custody=_custody(owner_epoch=0)),
            (True, "state_unreadable", "r-1"),
        ),
        (
            _row(custody=_custody(owner_epoch="3")),
            (True, "state_unreadable", "r-1"),
        ),
        (
            _row(custody=_custody(proof_digest="a" * 63)),
            (True, "state_unreadable", "r-1"),
        ),
        (
            _row(custody=_custody(registration_id="other")),
            (True, "state_unreadable", "r-1"),
        ),
        (
            _row(custody=_custody(custody_state="bogus")),
            (True, "state_unreadable", "r-1"),
        ),
        (
            _row(custody=_custody(custody_state=["owned"])),
            (True, "state_unreadable", "r-1"),
        ),
        (
            _row(custody=_custody(custody_state={})),
            (True, "state_unreadable", "r-1"),
        ),
        (_row(registration_readiness="stale"), (True, "state_unreadable", "r-1")),
        (
            _row(registration_readiness=["ready"]),
            (True, "state_unreadable", "r-1"),
        ),
        (
            _row(registration_readiness={}),
            (True, "state_unreadable", "r-1"),
        ),
        (
            _row(registration_readiness="paused"),
            (True, "registration_unresolved", "r-1"),
        ),
        (
            _row(registration_readiness="ready"),
            (False, "unprotected", "r-1"),
        ),
        ({}, (False, "unprotected", None)),
        (
            {"registration_id": "r-1", "host_registration_id": "tab-1"},
            (False, "unprotected", "r-1"),
        ),
        # Rule 6 / 7 combinations
        (
            _row(custody=_custody(), registration_readiness="ready"),
            (True, "custody_owned", "r-1"),
        ),
        (
            _row(
                custody=_custody(custody_state="owned"),
                chrome_pid=None,
                status="dormant",
            ),
            (True, "custody_owned", "r-1"),
        ),
        # v2 nullable proof — W1 shape
        (
            _row(
                custody=_custody(
                    proof_digest=None,
                    admission_op_id=None,
                    request_fingerprint=None,
                )
            ),
            (True, "custody_owned", "r-1"),
        ),
        (
            _row(
                custody=_custody(
                    custody_state="exited",
                    proof_digest=None,
                    admission_op_id=None,
                    request_fingerprint=None,
                    verified_exit={
                        "cleanup_op_id": "cleanup-1",
                        "chrome_pid": 4242,
                        "root_starttime_ticks": 9001,
                    },
                )
            ),
            (False, "verified_exit", "r-1"),
        ),
        (
            _row(
                custody=_custody(
                    proof_digest=None,
                    admission_op_id="admit-1",
                    request_fingerprint="fp-1",
                )
            ),
            (True, "custody_owned", "r-1"),
        ),
        (
            _row(custody={k: v for k, v in _custody().items() if k != "admission_op_id"}),
            (True, "state_unreadable", "r-1"),
        ),
        (
            _row(custody=_custody(request_fingerprint="")),
            (True, "state_unreadable", "r-1"),
        ),
        (
            _row(custody=_custody(request_fingerprint=7)),
            (True, "state_unreadable", "r-1"),
        ),
        (
            _row(
                custody=_custody(
                    proof_digest=None,
                    admission_op_id="",
                    request_fingerprint=None,
                )
            ),
            (True, "state_unreadable", "r-1"),
        ),
        # Rules 4–5
        (
            _row(custody=_custody(custody_state="transfer_pending")),
            (True, "transfer_pending", "r-1"),
        ),
        (
            _row(custody=_custody(custody_state="cleanup_pending")),
            (True, "cleanup_pending", "r-1"),
        ),
        (
            _row(registration_readiness="pending"),
            (True, "registration_unresolved", "r-1"),
        ),
    ],
)
def test_record_parse_and_precedence_fail_closed(
    row: dict[str, Any], expected: tuple[bool, str, str | None]
) -> None:
    decision = _decide(row)
    assert (decision.retain, decision.reason, decision.registration_id) == expected


def test_verified_exit_requires_exact_child() -> None:
    base = _row(
        custody=_custody(
            custody_state="exited",
            verified_exit={
                "cleanup_op_id": "cleanup-1",
                "chrome_pid": 4242,
                "root_starttime_ticks": 9001,
            },
        )
    )
    assert _decide(base) == CustodyDecision(False, "verified_exit", "r-1")

    ticks_off = copy.deepcopy(base)
    ticks_off["custody"]["verified_exit"]["root_starttime_ticks"] = 9002
    assert _decide(ticks_off) == CustodyDecision(True, "exit_unverified", "r-1")

    missing_ticks = copy.deepcopy(base)
    del missing_ticks["custody"]["verified_exit"]["root_starttime_ticks"]
    assert _decide(missing_ticks) == CustodyDecision(True, "exit_unverified", "r-1")

    row_ticks_none = copy.deepcopy(base)
    row_ticks_none["root_starttime_ticks"] = None
    assert _decide(row_ticks_none) == CustodyDecision(True, "exit_unverified", "r-1")

    pid_off = copy.deepcopy(base)
    pid_off["custody"]["verified_exit"]["chrome_pid"] = 4243
    assert _decide(pid_off) == CustodyDecision(True, "exit_unverified", "r-1")

    empty_cleanup = copy.deepcopy(base)
    empty_cleanup["custody"]["verified_exit"]["cleanup_op_id"] = ""
    assert _decide(empty_cleanup) == CustodyDecision(True, "exit_unverified", "r-1")

    no_verified = copy.deepcopy(base)
    del no_verified["custody"]["verified_exit"]
    assert _decide(no_verified) == CustodyDecision(True, "exit_unverified", "r-1")


def test_decision_is_pure_and_takes_no_lock(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    real_ports_lock = store.ports_lock
    real_open_lock = store.open_lock

    def _boom(*_a: object, **_k: object) -> None:
        raise AssertionError("custody_decision must not touch this")

    monkeypatch.setattr("time.time", _boom)
    monkeypatch.setattr("time.monotonic", _boom)
    monkeypatch.setattr("os.kill", _boom)
    monkeypatch.setattr(store, "load_active", _boom)
    monkeypatch.setattr(store, "ports_lock", _boom)
    monkeypatch.setattr(store, "open_lock", _boom)
    monkeypatch.setattr(
        "claude_bundles.cdp_registry.execution_state.row_execution_in_flight",
        _boom,
    )

    rows = [
        _row(
            custody=_custody(),
            execution_state={"state": "seated", "started_at": 0},
        ),
        _row(
            custody=_custody(),
            execution_state={"state": "streaming", "started_at": 0},
        ),
        _row(
            custody=_custody(),
            execution_state={"state": "seated", "started_at": 1_700_000_000},
        ),
        _row(custody=_custody()),
    ]
    for row in rows:
        assert _decide(row) == CustodyDecision(True, "custody_owned", "r-1")

    root = tmp_path / "cdp-registry"
    root.mkdir()
    regs = root / "registrations"
    regs.mkdir()
    monkeypatch.setattr(store, "REGISTRY_DIR", root)
    monkeypatch.setattr(store, "REGISTRY_LOG", root / "registry.jsonl")
    monkeypatch.setattr(store, "ACTIVE_JSON", root / "active.json")
    monkeypatch.setattr(store, "PORTS_LOCK", root / "ports.lock")
    monkeypatch.setattr(store, "REGISTRATIONS_DIR", regs)
    monkeypatch.setattr(store, "ports_lock", real_ports_lock)
    monkeypatch.setattr(store, "open_lock", real_open_lock)

    result: list[CustodyDecision] = []
    errors: list[BaseException] = []

    def worker() -> None:
        try:
            result.append(_decide(_row(custody=_custody())))
        except BaseException as exc:  # noqa: BLE001 — surface in main thread
            errors.append(exc)

    with store.ports_lock():
        worker_thread = threading.Thread(target=worker, daemon=True)
        worker_thread.start()
        worker_thread.join(timeout=5.0)
    assert not errors
    assert worker_thread.is_alive() is False
    assert result == [CustodyDecision(True, "custody_owned", "r-1")]
