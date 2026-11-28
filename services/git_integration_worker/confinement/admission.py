"""GIW-side confinement admission, probe, and argv prefixing."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

from universal_protocol.errors import ProtocolError

from services.git_integration_worker.config import load_config
from services.git_integration_worker.confinement.events import (
    emit_giw_confinement_armed,
    emit_giw_confinement_refused,
)

_CONFINEMENT_CODE = "confinement_unavailable"
_HELPER_REL = Path("services/git_integration_worker/confinement/helper_main.py")
_GIW_PYTHON = Path.home() / ".venvs/universal/bin/python"
_STRIPPED_TAIL_PREFIXES = ("PYTHON", "LD_")


class ConfinementUnavailable(ProtocolError):  # noqa: N818 — design envelope name
    """Typed refusal when checkout confinement cannot arm."""

    def __init__(
        self,
        *,
        basis: str,
        message: str,
        dispatch_id: str | None = None,
        retryable: bool = False,
        data: dict[str, object] | None = None,
    ) -> None:
        payload = dict(data or {})
        payload["basis"] = basis
        super().__init__(
            code=_CONFINEMENT_CODE,
            message=message,
            source="worker",
            retryable=retryable,
            data=payload,
        )
        self.basis = basis
        emit_giw_confinement_refused(
            dispatch_id=dispatch_id,
            basis=basis,
            data=payload,
        )


def giw_install_root() -> Path:
    """Repository root that owns the running GIW install."""
    return Path(__file__).resolve().parents[3]


def giw_pid_ns_inode() -> int:
    link = os.readlink(f"/proc/{os.getpid()}/ns/pid")
    return int(link.split("[", 1)[-1].rstrip("]"))


def _read_report_dict(path: Path) -> dict[str, object] | None:
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    return data if isinstance(data, dict) else None


def _report_refusal_data(path: Path, *, exit_code: int) -> dict[str, object]:
    data: dict[str, object] = {"exit_code": exit_code}
    report = _read_report_dict(path)
    if not report:
        return data
    for key in ("basis", "step", "errno"):
        if key in report and report[key] is not None:
            data[key] = report[key]
    return data


def resolve_helper_executable() -> Path:
    """Absolute helper path under the install root; refuse worktree shadows."""
    install = giw_install_root().resolve()
    here = (Path(__file__).resolve().parent / "helper_main.py").resolve()
    source = load_config().source_repo.resolve()
    candidates = [
        here,
        (install / _HELPER_REL).resolve(),
        (source / _HELPER_REL).resolve(),
    ]
    helper: Path | None = None
    for candidate in candidates:
        if candidate.is_file():
            helper = candidate
            break
    if helper is None:
        raise ConfinementUnavailable(
            basis="helper_missing",
            message="confinement helper missing under install",
            retryable=False,
        )
    if not os.path.isabs(str(helper)):
        raise ConfinementUnavailable(
            basis="helper_missing",
            message="confinement helper path is not absolute",
            retryable=False,
        )
    if not str(helper).startswith(str(install) + os.sep) and helper != install / _HELPER_REL:
        if install not in helper.parents:
            raise ConfinementUnavailable(
                basis="helper_missing",
                message="confinement helper is not under install root",
                retryable=False,
            )
    worktree_root = load_config().worktree_root.resolve()
    if str(helper).startswith(str(worktree_root) + os.sep) and helper != here:
        raise ConfinementUnavailable(
            basis="helper_missing",
            message="confinement helper resolves under a foreign lane worktree",
            retryable=False,
        )
    return helper


def giw_python_executable() -> Path:
    exe = _GIW_PYTHON if _GIW_PYTHON.is_file() else Path(sys.executable)
    if not exe.is_file():
        raise ConfinementUnavailable(
            basis="helper_missing",
            message="GIW venv python missing",
            retryable=False,
        )
    return exe.resolve()


def _fresh_report_path() -> Path:
    fd, raw = tempfile.mkstemp(prefix="giw-confinement-report-", suffix=".json")
    os.close(fd)
    return Path(raw)


def build_confined_argv(
    tail: list[str],
    *,
    report_path: Path | None = None,
    giw_ns: int | None = None,
    probe: bool = False,
) -> list[str]:
    """Prefix the Mechanism exec form in front of *tail*."""
    helper = resolve_helper_executable()
    report = report_path or _fresh_report_path()
    inode = giw_ns if giw_ns is not None else giw_pid_ns_inode()
    argv: list[str] = [
        str(giw_python_executable()),
        "-I",
        str(helper),
        "--report",
        str(report),
        "--giw-ns-inode",
        str(inode),
    ]
    if probe:
        argv.append("--probe")
    else:
        argv.append("--")
        argv.extend(tail)
    return argv


def _basis_from_report(path: Path) -> str | None:
    report = _read_report_dict(path)
    if report is None:
        return None
    basis = report.get("basis")
    return basis if isinstance(basis, str) else None


def _read_success_report(path: Path) -> tuple[int, int] | None:
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(data, dict):
        return None
    if data.get("basis"):
        return None
    init_pid = data.get("init_host_pid")
    inner_inode = data.get("inner_ns_inode")
    if isinstance(init_pid, int) and isinstance(inner_inode, int):
        return init_pid, inner_inode
    return None


def ensure_confinement_probe(*, dispatch_id: str | None = None) -> None:
    """Run ``helper --probe`` and refuse before any checkout exec."""
    report = _fresh_report_path()
    try:
        argv = build_confined_argv([], report_path=report, probe=True)
        proc = subprocess.run(
            argv,
            capture_output=True,
            text=True,
            check=False,
            env=_helper_subprocess_env(),
        )
    finally:
        pass
    if proc.returncode != 0:
        basis = _basis_from_report(report)
        if basis is None:
            basis = (
                "proc_mount_denied"
                if proc.returncode == 103
                else "namespace_identity_mismatch"
                if proc.returncode == 104
                else "unshare_denied"
            )
        raise ConfinementUnavailable(
            basis=basis,
            message=f"confinement probe failed (exit {proc.returncode})",
            dispatch_id=dispatch_id,
            retryable=False,
            data=_report_refusal_data(report, exit_code=proc.returncode),
        )


def attest_confinement_spawn(
    report_path: Path,
    *,
    dispatch_id: str | None = None,
) -> tuple[int, int]:
    """Attest a report written before tail release; emit armed when consistent."""
    parsed = _read_success_report(report_path)
    if parsed is None:
        basis = _basis_from_report(report_path) or "namespace_identity_mismatch"
        raise ConfinementUnavailable(
            basis=basis,
            message="confinement report missing or invalid after spawn",
            dispatch_id=dispatch_id,
            retryable=False,
        )
    init_pid, inner_inode = parsed
    giw_inode = giw_pid_ns_inode()
    if inner_inode == giw_inode:
        raise ConfinementUnavailable(
            basis="namespace_identity_mismatch",
            message="inner pid namespace inode matches GIW (not confined)",
            dispatch_id=dispatch_id,
            retryable=False,
        )
    emit_giw_confinement_armed(
        dispatch_id=dispatch_id,
        init_host_pid=init_pid,
        inner_ns_inode=inner_inode,
    )
    return init_pid, inner_inode


def strip_checkout_env_keys(env: dict[str, str]) -> dict[str, str]:
    """Drop keys that must not reach the helper interpreter."""
    return {
        k: v
        for k, v in env.items()
        if not any(k.startswith(p) for p in _STRIPPED_TAIL_PREFIXES)
    }


def _helper_subprocess_env() -> dict[str, str]:
    return strip_checkout_env_keys(os.environ.copy())


def tail_with_worktree_env(
    program_argv: list[str],
    env: dict[str, str],
    *,
    env_bin: str = "/usr/bin/env",
) -> list[str]:
    """Build a tail argv with worktree env as ``env(1)`` assignments after release."""
    tail: list[str] = [env_bin]
    for key in sorted(env):
        if key in os.environ and os.environ[key] == env[key]:
            continue
        tail.append(f"{key}={env[key]}")
    tail.extend(program_argv)
    return tail


def confined_subprocess_run(
    tail: list[str],
    *,
    dispatch_id: str | None = None,
    cwd: str | None = None,
    capture_output: bool = False,
    text: bool = False,
    timeout: float | None = None,
    check: bool = False,
) -> subprocess.CompletedProcess[str]:
    """Probe, wrap *tail*, and run under confinement."""
    ensure_confinement_probe(dispatch_id=dispatch_id)
    report = _fresh_report_path()
    argv = build_confined_argv(tail, report_path=report)
    proc = subprocess.run(
        argv,
        cwd=cwd,
        capture_output=capture_output,
        text=text,
        timeout=timeout,
        check=False,
        env=_helper_subprocess_env(),
    )
    if proc.returncode == 0:
        try:
            attest_confinement_spawn(report, dispatch_id=dispatch_id)
        except ConfinementUnavailable:
            pass
    elif proc.returncode != 0 and report.is_file():
        basis = _basis_from_report(report)
        if basis:
            raise ConfinementUnavailable(
                basis=basis,
                message=f"confined exec refused: {basis}",
                dispatch_id=dispatch_id,
                retryable=False,
                data=_report_refusal_data(report, exit_code=proc.returncode),
            )
    if check and proc.returncode != 0:
        raise subprocess.CalledProcessError(proc.returncode, proc.args, proc.stdout, proc.stderr)
    return proc


def confined_bridge_command(tail: list[str], *, dispatch_id: str | None) -> tuple[list[str], Path]:
    """Return prefixed argv for ``Client.launch_bridge`` and its report path."""
    ensure_confinement_probe(dispatch_id=dispatch_id)
    report = _fresh_report_path()
    return build_confined_argv(tail, report_path=report), report
