"""Host env for MCP image build context copy and sync-and-restart gate (offline)."""

from __future__ import annotations

import os
import re
import shlex
import stat
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[3]
BUILD_MCP = REPO_ROOT / "docker" / "scripts" / "build" / "build-mcp.sh"
SYNC_SCRIPT = REPO_ROOT / "scripts" / "sync-and-restart-mcp.sh"

pytestmark = pytest.mark.offline

_WORKSPACE_LINE = 'WORKSPACE_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"'
_PYTHONPATH_LINE = (
    'export PYTHONPATH="${WORKSPACE_ROOT}/libs:${WORKSPACE_ROOT}${PYTHONPATH:+:$PYTHONPATH}"'
)
_GATE_PY_LINE = 'GATE_PY="${WORKSPACE_ROOT}/libs/deploy_identity/mcp_restart_gate.py"'


def _sync_script_text() -> str:
    return SYNC_SCRIPT.read_text(encoding="utf-8")


def _head_through_gate_import() -> str:
    text = _sync_script_text()
    workspace_at = text.index(_WORKSPACE_LINE)
    gate_at = text.index(_GATE_PY_LINE)
    python_at = text.index('PYTHON="${PYTHON:-$HOME/.venvs/universal/bin/python}"')
    assert workspace_at < text.index(_PYTHONPATH_LINE) < python_at < gate_at
    script_dir = shlex.quote(str(REPO_ROOT / "scripts"))
    return (
        "set -eo pipefail\n"
        f'SCRIPT_DIR="{script_dir}"\n'
        f"{_WORKSPACE_LINE}\n"
        f"{_PYTHONPATH_LINE}\n"
        'PYTHON="${PYTHON:-$HOME/.venvs/universal/bin/python}"\n'
        f"{_GATE_PY_LINE}\n"
        'printf "%s\\n" "$PYTHONPATH"\n'
        '$PYTHON "$GATE_PY" --workspace-root "$WORKSPACE_ROOT" source-tree-sha\n'
    )


def test_build_mcp_rsync_does_not_preserve_owner_or_group() -> None:
    text = BUILD_MCP.read_text(encoding="utf-8")
    m = re.search(r"rsync\s+(-[^\s\\]+(?:\s+-[^\s\\]+)*)\s+\\\s*\n\s*--delete", text)
    assert m, "expected rsync build-context invocation before --delete"
    flags = m.group(1)
    assert "--no-group" in flags, "docker build context must not preserve group (chgrp on tmp/)"
    assert "--no-owner" in flags, "docker build context must not preserve owner"


def test_sync_script_exports_pythonpath_before_gate() -> None:
    text = _sync_script_text()
    workspace_at = text.index(_WORKSPACE_LINE)
    pythonpath_at = text.index(_PYTHONPATH_LINE)
    gate_at = text.index(_GATE_PY_LINE)
    assert workspace_at < pythonpath_at < gate_at


def _bare_invoke_env() -> dict[str, str]:
    """Minimal env: no inherited PYTHONPATH, venv, or pytest pythonpath."""
    home = os.environ["HOME"]
    return {"HOME": home, "PATH": "/usr/bin:/bin"}


def test_gate_source_tree_sha_without_caller_pythonpath() -> None:
    bare = _bare_invoke_env()
    proc = subprocess.run(
        ["env", "-i", f"HOME={bare['HOME']}", f"PATH={bare['PATH']}", "bash", "-c", _head_through_gate_import()],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    lines = [ln for ln in proc.stdout.strip().splitlines() if ln]
    assert len(lines) >= 2, proc.stdout
    pythonpath = lines[-2]
    tree_sha = lines[-1].strip()
    assert pythonpath.startswith(f"{REPO_ROOT}/libs:")
    assert f"{REPO_ROOT}" in pythonpath
    assert re.fullmatch(r"[0-9a-f]{64}", tree_sha), tree_sha


def _build_mcp_rsync_shell_block() -> str:
    text = BUILD_MCP.read_text(encoding="utf-8")
    start = text.index("rsync ")
    end = text.index('bash "${HELPER}"')
    return text[start:end]


def test_build_mcp_rsync_fake_shim_rejects_group_preservation(tmp_path: Path) -> None:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    log = tmp_path / "rsync.log"
    build_context = tmp_path / "ctx"
    build_context.mkdir()
    shim = bin_dir / "rsync"
    shim.write_text(
        f"""#!/usr/bin/env bash
echo "$@" >> {log}
for a in "$@"; do
  case "$a" in
    -g|--group) echo "rsync-shim: group preservation refused" >&2; exit 22 ;;
    -a)
      for b in "$@"; do
        case "$b" in
          --no-group) exit 0 ;;
        esac
      done
      echo "rsync-shim: archive without --no-group refused" >&2
      exit 22
      ;;
  esac
done
exit 0
""",
        encoding="utf-8",
    )
    shim.chmod(shim.stat().st_mode | stat.S_IXUSR)
    env = os.environ.copy()
    env["PATH"] = f"{bin_dir}:{env.get('PATH', '')}"
    body = (
        "set -euo pipefail\n"
        f"PROJECT_ROOT={shlex.quote(str(REPO_ROOT))}\n"
        f"BUILD_CONTEXT={shlex.quote(str(build_context))}\n"
        + _build_mcp_rsync_shell_block()
    )
    proc = subprocess.run(
        ["bash", "-c", body],
        cwd=str(REPO_ROOT),
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    assert log.exists() and log.read_text(encoding="utf-8").strip()
    assert "rsync-shim: group preservation refused" not in proc.stderr
    assert "rsync-shim: archive without --no-group refused" not in proc.stderr
