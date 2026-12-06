"""MCP image build and source-sync must ship plugin skill SOT trees for resolve_sot."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[3]
MCP_DOCKERFILE = REPO_ROOT / "services" / "mcp-server" / "Dockerfile"
SYNC_SCRIPT = REPO_ROOT / "scripts" / "sync-and-restart-mcp.sh"
SKILL_SOT_ROOT = "cursor-plugins/ulg-ecosystem/skills"
_PILOT_SLUGS = (
    "agent-bus-discipline",
    "mission-operator",
    "orchestration-lanes",
    "service-lifecycle",
)

pytestmark = pytest.mark.offline


def test_dockerfile_copies_skill_sot_tree_into_app() -> None:
    text = MCP_DOCKERFILE.read_text(encoding="utf-8")
    pattern = (
        rf"COPY\b.*{re.escape(SKILL_SOT_ROOT)}/\s+"
        rf"/app/{re.escape(SKILL_SOT_ROOT)}/"
    )
    assert re.search(pattern, text), (
        "Dockerfile must COPY plugin skill SOT tree under /app at the same relative path"
    )


def test_sync_script_tars_skill_sot_root() -> None:
    text = SYNC_SCRIPT.read_text(encoding="utf-8")
    assert f'_sync_tree_root_via_tar "{SKILL_SOT_ROOT}"' in text
    assert f'_note_synced_root "{SKILL_SOT_ROOT}"' in text


def test_pilot_plugin_skill_sots_present_on_hub_tree() -> None:
    base = REPO_ROOT / SKILL_SOT_ROOT
    for slug in _PILOT_SLUGS:
        path = base / slug / "SKILL.md"
        assert path.is_file(), f"missing hub SOT for pilot {slug}: {path}"
