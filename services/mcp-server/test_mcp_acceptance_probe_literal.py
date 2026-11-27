"""Acceptance probe protocol literal stays in the server common set."""

# ruff: noqa: E402

from __future__ import annotations

import sys
from pathlib import Path

MCP_SERVER_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(MCP_SERVER_DIR))

from deploy_identity.mcp_acceptance import (
    ACCEPTANCE_PROBE_PROTOCOL_VERSION,  # noqa: E402
)
from dual_endpoint_http import COMMON_PROTOCOL_VERSIONS  # noqa: E402


def test_acceptance_probe_literal_in_common_protocol_versions() -> None:
    assert ACCEPTANCE_PROBE_PROTOCOL_VERSION in COMMON_PROTOCOL_VERSIONS
