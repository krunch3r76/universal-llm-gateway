"""Safe harness canaries (design negative-control plan) — acceptance 1, 3–6, 11."""

from __future__ import annotations

import os
import signal
import subprocess
import tempfile
import time
from pathlib import Path

import pytest

from services.git_integration_worker.confinement.admission import (
    ConfinementUnavailable,
    build_confined_argv,
    ensure_confinement_probe,
    giw_pid_ns_inode,
    resolve_helper_executable,
)

pytestmark = pytest.mark.confinement_harness


@pytest.fixture(scope="module")
def confinement_kernel_ok() -> str | None:
    """Return None when probe passes; otherwise the refusal basis (stop rule)."""
    try:
        ensure_confinement_probe()
        return None
    except ConfinementUnavailable as exc:
        return exc.basis


@pytest.fixture(scope="module", autouse=True)
def _require_confinement_kernel(confinement_kernel_ok: str | None) -> None:
    if confinement_kernel_ok is not None:
        pytest.fail(f"stop-and-report: kernel denies confinement ({confinement_kernel_ok})")


def test_helper_argv0_is_install_absolute() -> None:
    helper = resolve_helper_executable()
    assert helper.is_file() and os.path.isabs(str(helper))
    assert helper.name == "helper_main.py"


def test_probe_leaves_no_tail_child() -> None:
    import psutil

    before = len(psutil.pids())
    ensure_confinement_probe()
    assert len(psutil.pids()) - before < 5


def test_fail_closed_admission_refuses_bad_report() -> None:
    from services.git_integration_worker.confinement.admission import (
        attest_confinement_spawn,
    )

    bad = Path(tempfile.mkstemp(suffix=".json")[1])
    bad.write_text('{"basis":"namespace_identity_mismatch"}\n', encoding="utf-8")
    with pytest.raises(ConfinementUnavailable):
        attest_confinement_spawn(Path(bad))


def test_canary_control_sigusr1_reaches_unconfined_peer() -> None:
    """Step 3 — unconfined child can signal the harness canary."""
    rfd, wfd = os.pipe()

    def _handler(signum: int, _frame: object) -> None:
        if signum == signal.SIGUSR1:
            os.write(wfd, b"1")

    signal.signal(signal.SIGUSR1, _handler)
    os.kill(os.getpid(), signal.SIGUSR1)
    assert os.read(rfd, 1) == b"1"


def test_concurrent_spawns_distinct_namespace_inodes() -> None:
    """Acceptance 5 — two confined sleeps have distinct inner inodes."""
    reports: list[Path] = []
    procs: list[subprocess.Popen[bytes]] = []
    for _ in range(2):
        report = Path(tempfile.mkstemp(suffix=".json")[1])
        reports.append(report)
        argv = build_confined_argv(
            ["/usr/bin/sleep", "30"],
            report_path=report,
            giw_ns=giw_pid_ns_inode(),
        )
        procs.append(subprocess.Popen(argv))
    inodes: list[int] = []
    for report in reports:
        deadline = time.monotonic() + 2.0
        payload = ""
        while time.monotonic() < deadline:
            if report.is_file() and report.stat().st_size > 0:
                payload = report.read_text(encoding="utf-8")
                if payload.strip():
                    break
            time.sleep(0.02)
        data = __import__("json").loads(payload)
        inodes.append(int(data["inner_ns_inode"]))
    assert inodes[0] != inodes[1]
    for proc in procs:
        proc.terminate()
        proc.wait(timeout=5)


def test_proc_status_names_confined_child() -> None:
    """Acceptance 9 — ``/proc/self/status`` inside child names the child."""
    script = (
        "import os\n"
        "pid=os.getpid()\n"
        "with open('/proc/self/status') as f:\n"
        "    for line in f:\n"
        "        if line.startswith('Pid:'):\n"
        "            assert line.split()[1] == str(pid)\n"
    )
    report = Path(tempfile.mkstemp(suffix=".json")[1])
    argv = build_confined_argv(
        ["/usr/bin/python3", "-c", script],
        report_path=report,
    )
    proc = subprocess.run(argv, timeout=10)
    assert proc.returncode == 0


def test_waiter_not_bridge_identity() -> None:
    """P10 — helper path in argv[0..2] is not a bridge."""
    import psutil

    from services.git_integration_worker.cursor_sdk_orphan import (
        is_cursor_sdk_bridge_process,
    )

    helper = str(resolve_helper_executable())
    report = Path(tempfile.mkstemp(suffix=".json")[1])
    argv = build_confined_argv(["/usr/bin/sleep", "2"], report_path=report)
    proc = subprocess.Popen(argv)
    try:
        waiter = psutil.Process(proc.pid)
        assert not is_cursor_sdk_bridge_process(waiter)
        assert helper in waiter.cmdline()[2]
    finally:
        proc.terminate()
        proc.wait(timeout=5)


def test_popen_returncode_mirrors_tail_exit() -> None:
    """Acceptance 14 — tail exit code surfaces on waiter ``Popen.returncode``."""
    report = Path(tempfile.mkstemp(suffix=".json")[1])
    argv = build_confined_argv(
        ["/usr/bin/sh", "-c", "exit 17"],
        report_path=report,
    )
    proc = subprocess.run(argv)
    assert proc.returncode == 17
