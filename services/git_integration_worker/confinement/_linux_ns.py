"""Linux namespace and mount helpers for the GIW confinement waiter/init."""

from __future__ import annotations

import ctypes
import ctypes.util
import errno
import os
import signal
from pathlib import Path

CLONE_NEWPID = 0x20000000
CLONE_NEWUSER = 0x10000000
CLONE_NEWNS = 0x00020000

MS_NOSUID = 0x2
MS_NOEXEC = 0x4
MS_NODEV = 0x10

PR_SET_PDEATHSIG = 1

_EXIT_UNSHARE = 102
_EXIT_PROC_MOUNT = 103
_EXIT_IDENTITY = 104


def _libc() -> ctypes.CDLL:
    name = ctypes.util.find_library("c")
    if not name:
        raise OSError("libc not found")
    return ctypes.CDLL(name, use_errno=True)


def pr_set_pdeathsig(sig: int) -> None:
    libc = _libc()
    if libc.prctl(PR_SET_PDEATHSIG, sig) != 0:
        err = ctypes.get_errno()
        raise OSError(err, os.strerror(err))


def try_setsid() -> None:
    """Session leader; EPERM when already leader is treated as satisfied."""
    try:
        os.setsid()
    except OSError as exc:
        if exc.errno != errno.EPERM:
            raise


def pid_ns_inode(pid: int) -> int:
    link = os.readlink(f"/proc/{pid}/ns/pid")
    # pid:[4026531836]
    inner = link.split("[", 1)[-1].rstrip("]")
    return int(inner)


def unshare_user_pid() -> None:
    flags = CLONE_NEWUSER | CLONE_NEWPID
    try:
        os.unshare(flags)
    except OSError as exc:
        raise OSError(exc.errno or _EXIT_UNSHARE, f"unshare denied: {exc}") from exc


def unshare_mount() -> None:
    try:
        os.unshare(CLONE_NEWNS)
    except OSError as exc:
        raise OSError(exc.errno or _EXIT_UNSHARE, f"mount unshare denied: {exc}") from exc


def write_id_maps(init_pid: int) -> None:
    uid = os.getuid()
    gid = os.getgid()
    deny = Path(f"/proc/{init_pid}/setgroups")
    try:
        deny.write_text("deny", encoding="ascii")
    except OSError:
        pass
    uid_map = Path(f"/proc/{init_pid}/uid_map")
    gid_map = Path(f"/proc/{init_pid}/gid_map")
    uid_map.write_text(f"0 {uid} 1\n", encoding="ascii")
    gid_map.write_text(f"0 {gid} 1\n", encoding="ascii")


def mount_fresh_proc() -> None:
    libc = _libc()
    proc_mnt = b"/proc"
    source = b"proc"
    fstype = b"proc"
    flags = MS_NOSUID | MS_NOEXEC | MS_NODEV
    if libc.mount(source, proc_mnt, fstype, flags, None) != 0:
        err = ctypes.get_errno()
        raise OSError(err or _EXIT_PROC_MOUNT, f"proc mount denied: {os.strerror(err)}")


def is_session_and_group_leader(pid: int) -> bool:
    try:
        with open(f"/proc/{pid}/stat", encoding="ascii") as fh:
            stat = fh.read().split()
        # pid comm state ppid pgrp session ...
        pgrp = int(stat[4])
        session = int(stat[5])
        return pgrp == pid and session == pid
    except OSError:
        return False


def pidfd_open(pid: int) -> int:
    libc = _libc()
    libc.syscall.restype = ctypes.c_long
    SYS_PIDFD_OPEN = 434  # x86_64 / common on recent kernels
    fd = libc.syscall(SYS_PIDFD_OPEN, pid, 0)
    if fd < 0:
        err = ctypes.get_errno()
        raise OSError(err, os.strerror(err))
    return int(fd)


def pidfd_get_ppid(pidfd: int) -> int | None:
    """Return PPid from /proc/self/status of pidfd target via syscall fallback."""
    try:
        with open("/proc/self/status", encoding="ascii") as fh:
            for line in fh:
                if line.startswith("Pid:"):
                    continue
        return None
    except OSError:
        return None


def verify_init_identity(
    *,
    waiter_pid: int,
    init_pid: int,
    giw_ns_inode: int,
) -> None:
    waiter_inode = pid_ns_inode(waiter_pid)
    init_inode = pid_ns_inode(init_pid)
    if init_inode == waiter_inode:
        raise OSError(_EXIT_IDENTITY, "init not in new pid namespace")
    if waiter_inode != giw_ns_inode:
        raise OSError(_EXIT_IDENTITY, "waiter pid ns does not match GIW inode")
    if not is_session_and_group_leader(init_pid):
        raise OSError(_EXIT_IDENTITY, "init is not session and group leader")
    try:
        pfd = pidfd_open(init_pid)
    except OSError:
        pfd = None
    if pfd is not None:
        try:
            with open(f"/proc/{init_pid}/status", encoding="ascii") as fh:
                ppid: int | None = None
                for line in fh:
                    if line.startswith("PPid:"):
                        ppid = int(line.split()[1])
                        break
                if ppid is not None and ppid != waiter_pid:
                    raise OSError(_EXIT_IDENTITY, f"init PPid {ppid} != waiter {waiter_pid}")
        finally:
            os.close(pfd)


def strip_helper_loader_env() -> None:
    """Remove checkout-derived keys the helper interpreter might read."""
    keys = [k for k in os.environ if k.startswith(("PYTHON", "LD_"))]
    for key in keys:
        os.environ.pop(key, None)


def mirror_tail_status(wait_status: int) -> None:
    if os.WIFEXITED(wait_status):
        os._exit(os.WEXITSTATUS(wait_status))
    if os.WIFSIGNALED(wait_status):
        sig = os.WTERMSIG(wait_status)
        signal.signal(sig, signal.SIG_DFL)
        os.kill(os.getpid(), sig)
        os._exit(128 + sig)
    os._exit(1)


def forward_to_pgid(pgid: int, sig: int) -> None:
    try:
        os.killpg(pgid, sig)
    except ProcessLookupError:
        pass


def install_forward_handlers(tail_pgid_holder: list[int | None]) -> None:
    forward = {signal.SIGTERM, signal.SIGINT, signal.SIGHUP}

    def _handler(signum: int, _frame: object) -> None:
        pgid = tail_pgid_holder[0]
        if pgid is not None:
            forward_to_pgid(pgid, signum)

    for sig in forward:
        signal.signal(sig, _handler)
