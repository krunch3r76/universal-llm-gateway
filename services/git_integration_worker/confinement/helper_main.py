#!/usr/bin/env python3
"""GIW confinement helper — ``python -I`` standalone (Opus §2 layout).

Waiter: host PID + host mount ns; inner init pid 1 mounts proc; tail inner pid ≥2.
"""

from __future__ import annotations

import argparse
import ctypes
import ctypes.util
import errno
import json
import os
import signal
import struct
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


def _close_extra_fds(keep: set[int]) -> None:
    keep |= {0, 1, 2}
    soft = os.sysconf("SC_OPEN_MAX")
    if soft < 0 or soft > 4096:
        soft = 4096
    for fd in range(3, soft):
        if fd not in keep:
            try:
                os.close(fd)
            except OSError:
                pass


def _write_report(path: Path, payload: dict[str, object]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, sort_keys=True) + "\n", encoding="utf-8")


def _waiter_fail(path: Path, *, step: str, err: int) -> int:
    try:
        _write_report(
            path,
            {"basis": "unshare_denied", "step": step, "errno": err},
        )
    except OSError:
        pass
    return _EXIT_UNSHARE


def _map_self_identity(report_path: Path, *, host_uid: int, host_gid: int) -> int | None:
    try:
        Path("/proc/self/setgroups").write_text("deny", encoding="ascii")
    except OSError as exc:
        return _waiter_fail(report_path, step="setgroups_deny", err=exc.errno or 1)
    try:
        Path("/proc/self/uid_map").write_text(
            f"{host_uid} {host_uid} 1\n", encoding="ascii"
        )
    except OSError as exc:
        return _waiter_fail(report_path, step="uid_map", err=exc.errno or 1)
    try:
        Path("/proc/self/gid_map").write_text(
            f"{host_gid} {host_gid} 1\n", encoding="ascii"
        )
    except OSError as exc:
        return _waiter_fail(report_path, step="gid_map", err=exc.errno or 1)
    return None


def _mount_fresh_proc() -> tuple[str, int]:
    libc = _libc()
    try:
        os.unshare(_CLONE_NEWNS)
    except OSError as exc:
        return "unshare_newns", exc.errno or 1
    if (
        libc.mount(b"proc", b"/proc", b"proc", _MS_NOSUID | _MS_NOEXEC | _MS_NODEV, None)
        != 0
    ):
        err = ctypes.get_errno() or 1
        return "mount_proc", err
    return "", 0


def _is_session_and_group_leader(pid: int) -> bool:
    try:
        with open(f"/proc/{pid}/stat", encoding="ascii") as fh:
            stat = fh.read().split()
        return int(stat[4]) == pid and int(stat[5]) == pid
    except OSError:
        return False


def _verify_init_identity(*, waiter_pid: int, init_pid: int, giw_ns_inode: int) -> bool:
    if _pid_ns_inode(init_pid) == _pid_ns_inode(waiter_pid):
        return False
    if _pid_ns_inode(waiter_pid) != giw_ns_inode:
        return False
    if not _is_session_and_group_leader(init_pid):
        return False
    try:
        with open(f"/proc/{init_pid}/status", encoding="ascii") as fh:
            for line in fh:
                if line.startswith("PPid:"):
                    if int(line.split()[1]) != waiter_pid:
                        return False
                    break
    except OSError:
        return False
    return True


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


def _init_process(
    *,
    report_path: Path,
    verify_write_fd: int,
    release_read_fd: int,
    status_write_fd: int,
    probe_only: bool,
    tail: list[str],
) -> None:
    libc = _libc()
    _try_setsid()
    if libc.prctl(_PR_SET_PDEATHSIG, signal.SIGKILL) != 0:
        os._exit(1)
    step, err = _mount_fresh_proc()
    if step:
        try:
            _write_report(
                report_path,
                {"basis": "proc_mount_denied", "step": step, "errno": err},
            )
        except OSError:
            pass
        os._exit(_EXIT_PROC_MOUNT)
    os.write(verify_write_fd, b"v")
    os.close(verify_write_fd)
    os.read(release_read_fd, 1)
    os.close(release_read_fd)
    if probe_only:
        os._exit(0)

    tail_pgid_holder: list[int | None] = [None]

    def _forward(signum: int, _frame: object) -> None:
        pgid = tail_pgid_holder[0]
        if pgid is not None:
            try:
                os.killpg(pgid, signum)
            except ProcessLookupError:
                pass

    for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        signal.signal(sig, _forward)

    tail_pid = os.fork()
    if tail_pid == 0:
        os.setpgid(0, 0)
        try:
            os.execvp(tail[0], tail)
        except OSError as exc:
            os._exit(exc.errno or 1)

    tail_pgid_holder[0] = os.getpgid(tail_pid)
    while True:
        try:
            _, status = os.waitpid(tail_pid, 0)
            os.write(status_write_fd, struct.pack("i", status))
            os.close(status_write_fd)
            os._exit(0)
        except ChildProcessError:
            os._exit(1)


def _waiter_supervise(
    *,
    init_pid: int,
    giw_ns_inode: int,
    report_path: Path,
    verify_read_fd: int,
    release_write_fd: int,
    status_read_fd: int,
    probe_only: bool,
    grace_s: float,
) -> int:
    if os.read(verify_read_fd, 1) != b"v":
        os.kill(init_pid, signal.SIGKILL)
        os.waitpid(init_pid, 0)
        if not report_path.is_file():
            try:
                _write_report(
                    report_path,
                    {"basis": "namespace_identity_mismatch", "step": "verify_ready"},
                )
            except OSError:
                pass
        return _EXIT_IDENTITY

    if not _verify_init_identity(
        waiter_pid=os.getpid(), init_pid=init_pid, giw_ns_inode=giw_ns_inode
    ):
        os.kill(init_pid, signal.SIGKILL)
        os.waitpid(init_pid, 0)
        try:
            _write_report(
                report_path,
                {"basis": "namespace_identity_mismatch", "step": "pre_release_check"},
            )
        except OSError:
            pass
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

    def _forward(signum: int, _frame: object) -> None:
        try:
            os.kill(init_pid, signum)
        except ProcessLookupError:
            pass

    for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        signal.signal(sig, _forward)

    if probe_only:
        _, status = os.waitpid(init_pid, 0)
        return 0 if os.WIFEXITED(status) and os.WEXITSTATUS(status) == 0 else 1

    deadline = time.monotonic() + grace_s
    status_buf = bytearray()
    while True:
        try:
            chunk = os.read(status_read_fd, 4 - len(status_buf))
            if chunk:
                status_buf.extend(chunk)
            if len(status_buf) == 4:
                (wait_status,) = struct.unpack("i", status_buf)
                os.waitpid(init_pid, 0)
                _mirror_tail_status(wait_status)
        except OSError:
            pass
        pid, st = os.waitpid(init_pid, os.WNOHANG)
        if pid != 0 and not status_buf:
            _mirror_tail_status(st)
        if time.monotonic() >= deadline:
            os.kill(init_pid, signal.SIGKILL)
            os.waitpid(init_pid, 0)
            os._exit(137)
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
    host_uid, host_gid = os.getuid(), os.getgid()
    try:
        os.unshare(_CLONE_NEWUSER)
    except OSError as exc:
        return _waiter_fail(report_path, step="unshare_newuser", err=exc.errno or 1)

    fail = _map_self_identity(report_path, host_uid=host_uid, host_gid=host_gid)
    if fail is not None:
        return fail

    try:
        os.unshare(_CLONE_NEWPID)
    except OSError as exc:
        return _waiter_fail(report_path, step="unshare_newpid", err=exc.errno or 1)

    verify_read_fd, verify_write_fd = os.pipe()
    release_read_fd, release_write_fd = os.pipe()
    status_read_fd, status_write_fd = os.pipe()

    init_pid = os.fork()
    if init_pid == 0:
        _close_extra_fds(
            {
                verify_write_fd,
                release_read_fd,
                status_write_fd,
            }
        )
        _init_process(
            report_path=report_path,
            verify_write_fd=verify_write_fd,
            release_read_fd=release_read_fd,
            status_write_fd=status_write_fd,
            probe_only=probe_only,
            tail=tail,
        )
        os._exit(1)

    _close_extra_fds(
        {
            verify_read_fd,
            release_write_fd,
            status_read_fd,
        }
    )

    return _waiter_supervise(
        init_pid=init_pid,
        giw_ns_inode=giw_ns_inode,
        report_path=report_path,
        verify_read_fd=verify_read_fd,
        release_write_fd=release_write_fd,
        status_read_fd=status_read_fd,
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
        try:
            _write_report(args.report, {"basis": "helper_missing", "step": "argv_tail"})
        except OSError:
            pass
        return 2
    return run_gate(
        giw_ns_inode=args.giw_ns_inode,
        report_path=args.report,
        probe_only=args.probe,
        tail=tail,
        grace_s=args.grace,
    )


if __name__ == "__main__":
    raise SystemExit(main())
