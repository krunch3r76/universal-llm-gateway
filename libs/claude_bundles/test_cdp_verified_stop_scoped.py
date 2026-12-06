"""F-W1: scoped ``cdp-host-*`` rows reach ``verified_stop`` group signalling (W2h)."""

from __future__ import annotations

import contextlib
import os
import shutil
import signal
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from claude_bundles import cdp_lane

pytestmark = pytest.mark.offline


@pytest.fixture(autouse=True)
def cdp_lane_signal_recorder() -> list[tuple[str, int, int]]:
    """Override package autouse recorder so integration cases may signal real children."""
    return []


def _row_for_live_pid(
    pid: int,
    *,
    scope_unit: str | None = None,
    ticks: int | None = None,
) -> dict[str, Any]:
    ident = cdp_lane.launch_identity(pid)
    stored_ticks = ticks if ticks is not None else ident.get("root_starttime_ticks")
    scope = scope_unit if scope_unit is not None else ident.get("scope_unit") or ""
    return {
        "registration_id": "fw1-test-rid",
        "port": 19223,
        "chrome_pid": pid,
        "root_starttime_ticks": stored_ticks,
        "scope_unit": scope,
    }


def _sleep_child_argv() -> list[str]:
    return [sys.executable, "-c", "import time; time.sleep(600)"]


def _scoped_popen(port: int, argv: list[str] | None = None) -> subprocess.Popen[bytes]:
    base = argv if argv is not None else _sleep_child_argv()
    launch = cdp_lane.scoped_launch_argv(base, port)
    return subprocess.Popen(
        launch,
        start_new_session=True,
        close_fds=True,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )


def _cdp_host_scope_from_cgroup(pid: int) -> str:
    cg = (Path("/proc") / str(pid) / "cgroup").read_text(encoding="utf-8", errors="replace")
    for line in cg.splitlines():
        if "cdp-host-" in line:
            return line.split("/")[-1].strip()
    raise AssertionError(f"no cdp-host scope in cgroup for pid {pid}: {cg!r}")


def _systemd_scope_usable() -> str | None:
    try:
        proc = subprocess.run(
            ["systemd-run", "--user", "--scope", "/bin/true"],
            capture_output=True,
            timeout=10,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return f"systemd-run probe failed: {exc}"
    if proc.returncode != 0:
        err = (proc.stderr or b"").decode("utf-8", "replace").strip()
        return f"systemd-run --user --scope /bin/true exited {proc.returncode}: {err}"
    if shutil.which("systemd-run") is None:
        return "systemd-run not on PATH"
    return None


def test_verified_stop_cdp_host_scope_signals_group() -> None:
    proc = subprocess.Popen(
        ["sleep", "120"],
        start_new_session=True,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        row = _row_for_live_pid(proc.pid, scope_unit="cdp-host-9223-1")
        sig_calls: list[tuple[int, int]] = []

        def _spy(pid: int) -> None:
            sig_calls.append((pid, signal.SIGTERM))

        assert cdp_lane.verified_stop(row, signal_child=_spy) == "stopped"
        assert sig_calls == [(proc.pid, signal.SIGTERM)]
    finally:
        with contextlib.suppress(ProcessLookupError):
            os.kill(proc.pid, signal.SIGKILL)
        proc.wait(timeout=5)


@pytest.mark.parametrize(
    "row_override,spawn",
    [
        ("tick_mismatch", True),
        ("bad_pid", False),
        ("caller_group", True),
    ],
)
def test_verified_stop_refused_sends_nothing(
    row_override: str, spawn: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    proc: subprocess.Popen[bytes] | None = None
    spy: list[int] = []
    try:
        if spawn:
            if row_override == "caller_group":
                proc = subprocess.Popen(
                    _sleep_child_argv(),
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
            else:
                proc = subprocess.Popen(
                    ["sleep", "120"],
                    start_new_session=True,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
            assert proc.pid > 1
            row = _row_for_live_pid(proc.pid, scope_unit="cdp-host-t")
            if row_override == "tick_mismatch":
                row["root_starttime_ticks"] = int(row["root_starttime_ticks"] or 0) + 99
        elif row_override == "bad_pid":
            row = {
                "registration_id": "fw1-bad",
                "port": 19223,
                "chrome_pid": 1,
                "root_starttime_ticks": 42,
                "scope_unit": "cdp-host-t",
            }
        else:
            raise AssertionError(row_override)

        if row_override == "caller_group":
            result = cdp_lane.verified_stop(row)
        else:
            result = cdp_lane.verified_stop(
                row, signal_child=lambda pid: spy.append(pid)
            )
        assert result == "refused"
        assert spy == []
    finally:
        if proc is not None:
            with contextlib.suppress(ProcessLookupError):
                os.kill(proc.pid, signal.SIGKILL)
            proc.wait(timeout=5)


def test_scoped_host_stop_reaches_child_systemd_run() -> None:
    skip = _systemd_scope_usable()
    if skip:
        pytest.skip(skip)
    port = 19224
    launch_argv = cdp_lane.scoped_launch_argv(_sleep_child_argv(), port)
    assert any(part.startswith("--unit=cdp-host-") for part in launch_argv)
    proc = _scoped_popen(port)
    receipt: dict[str, Any] = {}
    try:
        pid = proc.pid
        pgid = os.getpgid(pid)
        caller_pgid = os.getpgid(0)
        cgroup_text = (Path("/proc") / str(pid) / "cgroup").read_text(
            encoding="utf-8", errors="replace"
        )
        if "cdp-host-" not in cgroup_text:
            pytest.skip(
                "systemd-run on PATH but child cgroup has no cdp-host- unit "
                f"(cgroup={cgroup_text.strip()!r})"
            )
        scope = _cdp_host_scope_from_cgroup(pid)
        cgroup_line = next(
            line
            for line in (Path("/proc") / str(pid) / "cgroup")
            .read_text(encoding="utf-8", errors="replace")
            .splitlines()
            if "cdp-host-" in line
        )
        receipt = {
            "pid": pid,
            "pgid": pgid,
            "caller_pgid": caller_pgid,
            "scope_unit": scope,
            "cgroup_line": cgroup_line.strip(),
        }
        assert pgid == pid != caller_pgid
        assert scope.startswith(f"cdp-host-{port}-")
        row = _row_for_live_pid(pid, scope_unit=scope)
        assert cdp_lane.verified_stop(row) == "stopped"
        proc.wait(timeout=5)
        assert proc.returncode is not None
    finally:
        if proc.poll() is None:
            with contextlib.suppress(ProcessLookupError):
                os.kill(proc.pid, signal.SIGKILL)
            proc.wait(timeout=5)
    assert receipt.get("pid")


def test_scoped_host_stop_reaches_child_exec_shim(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(shutil, "which", lambda _cmd: None)
    argv = _sleep_child_argv()
    shim = ["/bin/sh", "-c", 'exec "$@"', "cdp-host-shim", *argv]
    proc = subprocess.Popen(
        shim,
        start_new_session=True,
        close_fds=True,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        pid = proc.pid
        assert os.getpgid(pid) == pid != os.getpgid(0)
        row = _row_for_live_pid(pid, scope_unit="cdp-host-t")
        assert cdp_lane.verified_stop(row) == "stopped"
        proc.wait(timeout=5)
    finally:
        if proc.poll() is None:
            with contextlib.suppress(ProcessLookupError):
                os.kill(proc.pid, signal.SIGKILL)
            proc.wait(timeout=5)


def test_verified_stop_legacy_path_env_off_and_null_ticks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from claude_bundles import cdp_registry as reg

    killed: list[int] = []
    monkeypatch.setattr(reg, "_kill_listener", killed.append)

    row_null_ticks = {
        "registration_id": "legacy-null-ticks",
        "port": 9227,
        "chrome_pid": 4242,
        "root_starttime_ticks": None,
    }
    assert cdp_lane.verified_stop(row_null_ticks) == "legacy"
    assert killed == [9227]

    killed.clear()
    monkeypatch.setenv("ULG_CDP_VERIFIED_STOP", "0")
    row_with_ticks = {
        "registration_id": "legacy-env-off",
        "port": 9228,
        "chrome_pid": 4242,
        "root_starttime_ticks": 99,
    }
    assert cdp_lane.verified_stop(row_with_ticks) == "legacy"
    assert killed == [9228]


def test_verified_stop_never_returns_signals_only() -> None:
    proc = subprocess.Popen(
        ["sleep", "60"],
        start_new_session=True,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        row = _row_for_live_pid(proc.pid, scope_unit="cdp-host-shim")
        out = cdp_lane.verified_stop(row, signal_child=lambda _pid: None)
        assert out != "signals_only"
        assert out == "stopped"
    finally:
        with contextlib.suppress(ProcessLookupError):
            os.kill(proc.pid, signal.SIGKILL)
        proc.wait(timeout=5)
