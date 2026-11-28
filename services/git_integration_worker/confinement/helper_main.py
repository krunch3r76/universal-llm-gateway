#!/usr/bin/env python3
"""GIW confinement helper — standalone for ``python -I <this-file>``.

Waiter stays in the host PID namespace (GIW-visible). Init unshares user+pid,
mounts fresh procfs, execs the checkout tail unchanged.
"""

from __future__ import annotations

import argparse
import ctypes
import ctypes.util
import errno
import json
import os
import signal
import time
from pathlib import Path

_CLONE_NEWPID = 0x20000000
_CLONE_NEWUSER = 0x10000000
_CLONE_NEWNS = 0x00020000
_MS_NOSUID, _MS_NOEXEC, _MS_NODEV = 0x2, 0x4, 0x10
_PR_SET_PDEATHSIG = 1
_EXIT_UNSHARE = 102
_EXIT_PROC_MOUNT = 103
_EXIT_IDENTITY = 104
_GRACE_TIMEOUT_S = 10.0
_REPORT_BASIS_KEY = "basis"


def _libc() -> ctypes.CDLL:
    name = ctypes.util.find_library("c")
    if not name:
        raise OSError("libc not found")
    return ctypes.CDLL(name, use_errno=True)


def _try_setsid() -> None:
    try:
        os.setsid()
    except OSError as exc:
        if exc.errno != errno.EPERM:
            raise


def _pid_ns_inode(pid: int) -> int:
    link = os.readlink(f"/proc/{pid}/ns/pid")
    return int(link.split("[", 1)[-1].rstrip("]"))


def _write_id_maps(init_pid: int) -> None:
    uid, gid = os.getuid(), os.getgid()
    try:
        Path(f"/proc/{init_pid}/setgroups").write_text("deny", encoding="ascii")
    except OSError:
        pass
    Path(f"/proc/{init_pid}/uid_map").write_text(f"0 {uid} 1\n", encoding="ascii")
    Path(f"/proc/{init_pid}/gid_map").write_text(f"0 {gid} 1\n", encoding="ascii")


def _mount_fresh_proc() -> None:
    libc = _libc()
    if (
        libc.mount(b"proc", b"/proc", b"proc", _MS_NOSUID | _MS_NOEXEC | _MS_NODEV, None)
        != 0
    ):
        err = ctypes.get_errno()
        raise OSError(err or _EXIT_PROC_MOUNT, os.strerror(err))


def _is_session_and_group_leader(pid: int) -> bool:
    try:
        with open(f"/proc/{pid}/stat", encoding="ascii") as fh:
            stat = fh.read().split()
        return int(stat[4]) == pid and int(stat[5]) == pid
    except OSError:
        return False


def _verify_init_identity(*, waiter_pid: int, init_pid: int, giw_ns_inode: int) -> None:
    if _pid_ns_inode(init_pid) == _pid_ns_inode(waiter_pid):
        raise OSError(_EXIT_IDENTITY, "init not in new pid namespace")
    if _pid_ns_inode(waiter_pid) != giw_ns_inode:
        raise OSError(_EXIT_IDENTITY, "waiter pid ns mismatch")
    if not _is_session_and_group_leader(init_pid):
        raise OSError(_EXIT_IDENTITY, "init not session leader")
    with open(f"/proc/{init_pid}/status", encoding="ascii") as fh:
        for line in fh:
            if line.startswith("PPid:"):
                ppid = int(line.split()[1])
                if ppid != waiter_pid:
                    raise OSError(_EXIT_IDENTITY, "init PPid mismatch")
                break


def _strip_loader_env() -> None:
    for key in list(os.environ):
        if key.startswith(("PYTHON", "LD_")):
            del os.environ[key]


def _mirror_tail_status(wait_status: int) -> None:
    if os.WIFEXITED(wait_status):
        os._exit(os.WEXITSTATUS(wait_status))
    if os.WIFSIGNALED(wait_status):
        sig = os.WTERMSIG(wait_status)
        signal.signal(sig, signal.SIG_DFL)
        os.kill(os.getpid(), sig)
    os._exit(1)


def _write_report(path: Path, payload: dict[str, object]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, sort_keys=True) + "\n", encoding="utf-8")


def _write_failure_report(path: Path, basis: str) -> None:
    try:
        _write_report(path, {_REPORT_BASIS_KEY: basis})
    except OSError:
        pass


def _init_process(
    *,
    map_ready_write_fd: int,
    map_done_read_fd: int,
    report_path: Path,
    verify_ready_write_fd: int,
    release_read_fd: int,
    probe_only: bool,
    tail: list[str],
) -> None:
    libc = _libc()
    try:
        os.unshare(_CLONE_NEWUSER)
    except OSError as exc:
        os._exit(getattr(exc, "errno", None) or _EXIT_UNSHARE)
    os.write(map_ready_write_fd, b"r")
    os.close(map_ready_write_fd)
    os.read(map_done_read_fd, 1)
    os.close(map_done_read_fd)
    try:
        os.unshare(_CLONE_NEWPID)
    except OSError as exc:
        os._exit(getattr(exc, "errno", None) or _EXIT_UNSHARE)
    _try_setsid()
    if libc.prctl(_PR_SET_PDEATHSIG, signal.SIGKILL) != 0:
        os._exit(1)
    try:
        os.unshare(_CLONE_NEWNS)
        _mount_fresh_proc()
    except OSError:
        _write_failure_report(report_path, "proc_mount_denied")
        os._exit(_EXIT_PROC_MOUNT)
    os.write(verify_ready_write_fd, b"v")
    os.close(verify_ready_write_fd)
    os.read(release_read_fd, 1)
    os.close(release_read_fd)
    if probe_only:
        os._exit(0)
    os.setpgid(0, 0)
    os.execvp(tail[0], tail)


def _waiter_supervise(
    *,
    init_pid: int,
    giw_ns_inode: int,
    report_path: Path,
    verify_ready_read_fd: int,
    release_write_fd: int,
    probe_only: bool,
    grace_s: float,
) -> int:
    ready = os.read(verify_ready_read_fd, 1)
    if ready != b"v":
        os.kill(init_pid, signal.SIGKILL)
        os.waitpid(init_pid, 0)
        if report_path.is_file():
            try:
                data = json.loads(report_path.read_text(encoding="utf-8"))
                basis = data.get("basis") if isinstance(data, dict) else None
                if basis == "proc_mount_denied":
                    return _EXIT_PROC_MOUNT
            except (OSError, json.JSONDecodeError):
                pass
        _write_failure_report(report_path, "namespace_identity_mismatch")
        return _EXIT_IDENTITY
    os.close(verify_ready_read_fd)
    try:
        _verify_init_identity(
            waiter_pid=os.getpid(), init_pid=init_pid, giw_ns_inode=giw_ns_inode
        )
    except OSError:
        os.kill(init_pid, signal.SIGKILL)
        os.waitpid(init_pid, 0)
        _write_failure_report(report_path, "namespace_identity_mismatch")
        return _EXIT_IDENTITY
    inner_inode = _pid_ns_inode(init_pid)
    try:
        _write_report(
            report_path,
            {"init_host_pid": init_pid, "inner_ns_inode": inner_inode},
        )
    except OSError:
        os.kill(init_pid, signal.SIGKILL)
        os.waitpid(init_pid, 0)
        return 1
    os.write(release_write_fd, b"x")
    os.close(release_write_fd)
    if probe_only:
        _, status = os.waitpid(init_pid, 0)
        return 0 if os.WIFEXITED(status) and os.WEXITSTATUS(status) == 0 else 1

    def _forward(signum: int, _frame: object) -> None:
        try:
            os.kill(init_pid, signum)
        except ProcessLookupError:
            pass

    for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        signal.signal(sig, _forward)
    deadline = time.monotonic() + grace_s
    while True:
        pid, status = os.waitpid(init_pid, os.WNOHANG)
        if pid != 0:
            _mirror_tail_status(status)
        if time.monotonic() >= deadline:
            os.kill(init_pid, signal.SIGKILL)
            _, status = os.waitpid(init_pid, 0)
            _mirror_tail_status(status)
        time.sleep(0.05)


def run_gate(
    *,
    giw_ns_inode: int,
    report_path: Path,
    probe_only: bool,
    tail: list[str],
    grace_s: float,
) -> int:
    _strip_loader_env()
    _try_setsid()
    map_ready_read_fd, map_ready_write_fd = os.pipe()
    map_done_read_fd, map_done_write_fd = os.pipe()
    verify_ready_read_fd, verify_ready_write_fd = os.pipe()
    release_read_fd, release_write_fd = os.pipe()
    init_pid = os.fork()
    if init_pid == 0:
        os.close(map_ready_read_fd)
        os.close(map_done_write_fd)
        os.close(verify_ready_read_fd)
        os.close(release_write_fd)
        try:
            _init_process(
                map_ready_write_fd=map_ready_write_fd,
                map_done_read_fd=map_done_read_fd,
                report_path=report_path,
                verify_ready_write_fd=verify_ready_write_fd,
                release_read_fd=release_read_fd,
                probe_only=probe_only,
                tail=tail,
            )
        except OSError:
            os._exit(1)
        os._exit(1)
    os.close(map_ready_write_fd)
    os.close(map_done_read_fd)
    os.close(release_read_fd)
    if os.read(map_ready_read_fd, 1) != b"r":
        os.kill(init_pid, signal.SIGKILL)
        os.waitpid(init_pid, 0)
        _write_failure_report(report_path, "unshare_denied")
        return _EXIT_UNSHARE
    os.close(map_ready_read_fd)
    try:
        _write_id_maps(init_pid)
    except OSError:
        os.kill(init_pid, signal.SIGKILL)
        os.waitpid(init_pid, 0)
        _write_failure_report(report_path, "unshare_denied")
        return _EXIT_UNSHARE
    os.write(map_done_write_fd, b"m")
    os.close(map_done_write_fd)
    os.close(verify_ready_write_fd)
    return _waiter_supervise(
        init_pid=init_pid,
        giw_ns_inode=giw_ns_inode,
        report_path=report_path,
        verify_ready_read_fd=verify_ready_read_fd,
        release_write_fd=release_write_fd,
        probe_only=probe_only,
        grace_s=grace_s,
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="GIW confinement helper")
    parser.add_argument("--probe", action="store_true")
    parser.add_argument("--report", required=True, type=Path)
    parser.add_argument("--giw-ns-inode", required=True, type=int)
    parser.add_argument("--grace", type=float, default=_GRACE_TIMEOUT_S)
    parser.add_argument("tail", nargs=argparse.REMAINDER)
    args = parser.parse_args(argv)
    tail = args.tail
    if tail and tail[0] == "--":
        tail = tail[1:]
    if not args.probe and not tail:
        _write_failure_report(args.report, "helper_missing")
        return 2
    try:
        return run_gate(
            giw_ns_inode=args.giw_ns_inode,
            report_path=args.report,
            probe_only=args.probe,
            tail=tail,
            grace_s=args.grace,
        )
    except OSError as exc:
        errno_val = getattr(exc, "errno", None)
        if errno_val == _EXIT_PROC_MOUNT:
            _write_failure_report(args.report, "proc_mount_denied")
            return _EXIT_PROC_MOUNT
        if errno_val == _EXIT_UNSHARE:
            _write_failure_report(args.report, "unshare_denied")
            return _EXIT_UNSHARE
        raise


if __name__ == "__main__":
    raise SystemExit(main())
