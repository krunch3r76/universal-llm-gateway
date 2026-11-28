"""Unit tests for MCP sync acceptance (I4 in-container, no mount HTTP)."""

from __future__ import annotations

import json

import pytest

from deploy_identity.mcp_acceptance import (
    ACCEPTANCE_PROBE_PROTOCOL_VERSION,
    probe_protocol_in_container,
)

pytestmark = pytest.mark.offline


def test_probe_protocol_in_container_success(monkeypatch: pytest.MonkeyPatch) -> None:
    payload = {
        "present": True,
        "supported": ["2025-11-25", "2026-07-28"],
    }

    class _Proc:
        returncode = 0
        stdout = json.dumps(payload).encode()

    def _run(_cmd, **_kw):  # type: ignore[no-untyped-def]
        assert "dual_endpoint_http" in _cmd[-1]
        assert ACCEPTANCE_PROBE_PROTOCOL_VERSION in _cmd[-1]
        return _Proc()

    monkeypatch.setattr(
        "deploy_identity.mcp_acceptance.subprocess.run",
        _run,
    )
    ok, obs = probe_protocol_in_container()
    assert ok is True
    assert obs["present"] is True


def test_probe_protocol_in_container_docker_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _Proc:
        returncode = 125
        stdout = b""

    monkeypatch.setattr(
        "deploy_identity.mcp_acceptance.subprocess.run",
        lambda *_a, **_k: _Proc(),
    )
    ok, obs = probe_protocol_in_container()
    assert ok is False
    assert obs.get("error") == "docker_exec_failed"
