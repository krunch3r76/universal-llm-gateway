"""P-R recover-to-original (W3a): R6 selectors R1-R6 and R14-R16.

Every case runs the real lock, store, journal and custody decision on a
private registry. Seeded rows ("labeled setup") stand in for another actor and
name a child through a fake ``/proc`` (``cdp_lane.PROC_ROOT``, field 22 =
start ticks). R14-R16 use the real ``/proc`` and real inert children owned by
``Supervisor``, which signals only through the ``os.kill`` captured at import.
"""

from __future__ import annotations

import contextlib
import json
import os
import shutil
import signal
import subprocess
import sys
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest

from claude_bundles import cdp_lane
from claude_bundles import cdp_registry as reg
from claude_bundles import cdp_registry_store as store
from claude_bundles.cdp_registry import dormant, hygiene, lifecycle
from claude_bundles.cdp_registry.custody import RegistrationPaused, custody_decision
from claude_bundles.cdp_registry.custody_write import CustodyJob
from claude_bundles.cdp_registry.hygiene import _pid_alive as _real_pid_alive
from claude_bundles.cdp_registry.models import RegistryError

pytestmark = pytest.mark.offline

# Captured at import, before the package's autouse recorder replaces them.
_REAL_KILL = os.kill
_REAL_KILLPG = os.killpg
assert type(_REAL_KILL).__name__ == "builtin_function_or_method"
assert type(_REAL_KILLPG).__name__ == "builtin_function_or_method"

JOB = CustodyJob("service_execution", "e-1")
_CHILD_TAG = "pr-recover-child"
_INERT = [sys.executable, "-c", f"import time; time.sleep(600)  # {_CHILD_TAG}"]
_TERM_DELAY = (
    f"# {_CHILD_TAG}\n"
    "import os,signal,time\n"
    "def _h(*_a):\n    time.sleep(0.5)\n    os._exit(0)\n"
    "signal.signal(signal.SIGTERM, _h)\n"
    "print('ready', flush=True)\ntime.sleep(600)\n"
)
_RACER = (
    f"# {_CHILD_TAG}\n"
    "import sys, time\n"
    "from pathlib import Path\n"
    "from claude_bundles import cdp_registry as reg\n"
    "from claude_bundles import cdp_registry_store as store\n"
    "from claude_bundles.cdp_registry import lifecycle\n"
    "from claude_bundles.cdp_registry.custody import RegistrationPaused\n"
    "from claude_bundles.cdp_registry.custody_write import CustodyJob\n"
    "root = Path(sys.argv[1])\n"
    "for mod in (store, reg):\n"
    "    mod.REGISTRY_DIR = root\n"
    "    mod.REGISTRY_LOG = root / 'registry.jsonl'\n"
    "    mod.ACTIVE_JSON = root / 'active.json'\n"
    "    mod.PORTS_LOCK = root / 'ports.lock'\n"
    "    mod.REGISTRATIONS_DIR = root / 'registrations'\n"
    "print('ready ' + lifecycle.__file__, flush=True)\n"
    "sys.stdin.readline()\n"
    "started = time.monotonic()\n"
    "try:\n"
    "    reg.reattach(sys.argv[2], holder='project-ask-222',\n"
    "                 job=CustodyJob.registry_cli(), owner_binding_id=sys.argv[3])\n"
    "    answer = 'got-row'\n"
    "except RegistrationPaused as exc:\n"
    "    answer = 'paused ' + str(exc.data.get('reason'))\n"
    "except reg.RegistryError as exc:\n"
    "    answer = ('unknown-id' if 'unknown registration_id' in str(exc)\n"
    "              else 'error ' + str(exc))\n"
    "print(answer, flush=True)\n"
    "print('waited %.3f' % (time.monotonic() - started), flush=True)\n"
)
_PAUSE_RETRYABLE = {
    "custody_owned": False,
    "state_unreadable": False,
    "exit_unverified": True,
    "registration_unresolved": True,
    "transfer_pending": True,
    "cleanup_pending": True,
}


def _children_of_self() -> set[int]:
    """Return the pids whose parent is this process, read from the real /proc."""
    me = os.getpid()
    found: set[int] = set()
    for entry in Path("/proc").iterdir():
        if not entry.name.isdigit():
            continue
        try:
            text = (entry / "stat").read_text()
            parent = int(text[text.rindex(")") + 1 :].split()[1])
        except (OSError, ValueError, IndexError):
            continue
        if parent == me:
            found.add(int(entry.name))
    return found


@dataclass
class Probe:
    """What a case must leave untouched: mints, relaunches and events."""

    mints: list[dict[str, Any]] = field(default_factory=list)
    relaunches: list[tuple[str, dict[str, Any]]] = field(default_factory=list)
    emitted: list[Any] = field(default_factory=list)


@pytest.fixture
def probe(g1_registry_isolation, monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    """Private registry with a mint spy, a relaunch recorder and an event sink."""
    assert store.ACTIVE_JSON.is_relative_to(tmp_path)
    assert store.REGISTRY_LOG.is_relative_to(tmp_path)
    record = Probe()
    real_register = reg.register_lane

    def _register_spy(*args: Any, **kwargs: Any) -> Any:
        record.mints.append(kwargs)
        return real_register(*args, **kwargs)

    def _relaunch(registration_id: str, **kwargs: Any) -> str:
        record.relaunches.append((registration_id, kwargs))
        return "relaunched"

    monkeypatch.setattr(reg, "register_lane", _register_spy)
    monkeypatch.setattr(dormant, "relaunch_dormant", _relaunch)
    monkeypatch.setattr(
        "claude_bundles.cdp_registry_events.emit", record.emitted.append
    )
    return record


class FakeProc:
    """A fake ``/proc`` whose stat files name a child by pid and start ticks."""

    def __init__(self, root: Path) -> None:
        self.root = root

    def set(self, pid: int, ticks: int) -> None:
        stat_dir = self.root / str(pid)
        stat_dir.mkdir(parents=True, exist_ok=True)
        zeros = " ".join(["0"] * 18)
        (stat_dir / "stat").write_text(f"{pid} (chrome) S {zeros} {ticks} 0\n")

    def garble(self, pid: int) -> None:
        stat_dir = self.root / str(pid)
        stat_dir.mkdir(parents=True, exist_ok=True)
        (stat_dir / "stat").write_text("not a stat line\n")

    def remove(self, pid: int) -> None:
        shutil.rmtree(self.root / str(pid))


@pytest.fixture
def fake_proc(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> FakeProc:
    root = tmp_path / "proc"
    root.mkdir()
    monkeypatch.setattr(cdp_lane, "PROC_ROOT", root)
    return FakeProc(root)


class Supervisor:
    """Owns the real children; ``wait`` is the only exit witness."""

    def __init__(self) -> None:
        self.children: dict[int, subprocess.Popen[str]] = {}
        self.stray: list[tuple[str, int, int]] = []
        self.code: str | None = None
        self.root: Path | None = None

    def launch(self, port: int, profile: Path) -> int:
        profile.mkdir(parents=True, exist_ok=True)
        argv = _INERT if self.code is None else [sys.executable, "-c", self.code]
        child = subprocess.Popen(
            argv,
            stdout=subprocess.PIPE if self.code else subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            text=True,
            start_new_session=True,
            close_fds=True,
        )
        self.children[child.pid] = child
        if self.code is not None:
            assert child.stdout is not None
            assert child.stdout.readline().strip() == "ready"
        return child.pid

    def adopt(self, child: subprocess.Popen[str]) -> None:
        self.children[child.pid] = child

    def alive(self, pid: int) -> bool:
        return self.children[pid].poll() is None

    def wait_exit(self, pid: int, timeout: float = 5.0) -> bool:
        try:
            self.children[pid].wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            return False
        return True

    def cleanup(self) -> None:
        """Kill every child still running with the real ``os.kill`` and reap it."""
        for child in self.children.values():
            if child.poll() is None:
                with contextlib.suppress(ProcessLookupError):
                    _REAL_KILL(child.pid, signal.SIGKILL)
            child.wait(timeout=10)
            assert child.returncode is not None, f"child {child.pid} was not reaped"
            for stream in (child.stdin, child.stdout):
                if stream is not None:
                    stream.close()


@pytest.fixture
def sup(probe: Probe, g1_registry_isolation, monkeypatch: pytest.MonkeyPatch):
    """Real pid liveness and one child supervisor on the private registry.

    The package's autouse recorder turns ``os.kill`` / ``os.killpg`` into
    no-ops. Here they deliver again, but only to the supervisor's own children
    (and the signal-0 probe); anything else is recorded in ``stray`` and never
    sent. Teardown reaps every child and checks that this process has the same
    children it started with.
    """
    children_before = _children_of_self()
    supervisor = Supervisor()

    def _kill(pid: int, sig: int) -> None:
        if sig == 0 or pid in supervisor.children:
            _REAL_KILL(pid, sig)
        else:
            supervisor.stray.append(("kill", pid, sig))

    def _killpg(pgid: int, sig: int) -> None:
        if pgid in supervisor.children:
            _REAL_KILLPG(pgid, sig)
        else:
            supervisor.stray.append(("killpg", pgid, sig))

    monkeypatch.setattr(os, "kill", _kill)
    monkeypatch.setattr(os, "killpg", _killpg)
    monkeypatch.setattr(hygiene, "_pid_alive", _real_pid_alive)
    monkeypatch.setattr(
        "services.git_integration_worker.cse_session_holders.release_holder_remote",
        lambda **_kw: None,
    )
    supervisor.root = g1_registry_isolation.registry_root
    try:
        yield supervisor
    finally:
        supervisor.cleanup()
    assert supervisor.stray == [], "a case tried to signal a process it does not own"
    assert _children_of_self() == children_before, "a case left a child behind"


def _register(sup: Supervisor, *, job: CustodyJob | None = JOB, **kwargs: Any) -> Any:
    seat = reg.register_lane(
        holder=kwargs.pop("holder", "project-ask-111"),
        purpose=kwargs.pop("purpose", "ask"),
        launch_chrome=sup.launch,
        is_listening=lambda _p: False,
        job=job,
        **kwargs,
    )
    # The first process is gone: its driver flock went with its descriptors.
    reg._release_driver_lock(seat.registration_id)
    return seat


def _row(rid: str) -> dict[str, Any]:
    return store.load_active()[rid]


def _custody(rid: str, *, binding: str = "ob-1", **fields: Any) -> dict[str, Any]:
    """Labeled setup: a schema-1 custody record with null proof fields."""
    return {
        "schema": 1,
        "registration_id": rid,
        "job_authority": "service_execution",
        "job_id": "e-1",
        "owner_binding_id": binding,
        "owner_epoch": 1,
        "owner_ref": "project-ask-111",
        "proof_digest": None,
        "admission_op_id": None,
        "request_fingerprint": None,
        "custody_state": "owned",
        **fields,
    }


def _seed(
    rid: str,
    *,
    pid: int | None,
    ticks: int | None,
    status: str = "active",
    holder: str = "project-ask-111",
    custody: dict[str, Any] | None | str = "owned",
    port: int = 19101,
    **fields: Any,
) -> dict[str, Any]:
    """Labeled setup: write a whole row under the real lock."""
    row: dict[str, Any] = {
        "registration_id": rid,
        "port": port,
        "profile_suffix": f"reg-{rid}",
        "profile": f"/tmp/claude-ai-chrome-profile-reg-{rid}",
        "holder": holder,
        "holder_pid": 111,
        "purpose": "ask",
        "status": status,
        "chrome_pid": pid,
        "root_starttime_ticks": ticks,
        "started_at": 1.0,
        **fields,
    }
    if custody == "owned":
        row["custody"] = _custody(rid)
    elif custody is not None:
        row["custody"] = custody
    with store.ports_lock():
        active = store.load_active()
        active[rid] = row
        store.write_active(active)
    return row


def _state() -> tuple[bytes, int]:
    """The "unchanged" witness: ``active.json`` bytes and the journal length."""
    log = store.REGISTRY_LOG
    lines = len(log.read_text().splitlines()) if log.exists() else 0
    return store.ACTIVE_JSON.read_bytes(), lines


def _journal_events() -> list[str]:
    if not store.REGISTRY_LOG.exists():
        return []
    return [
        json.loads(line)["event"]
        for line in store.REGISTRY_LOG.read_text().splitlines()
        if line.strip()
    ]


def _attempt(call: Callable[[], Any]) -> Any:
    """Return the call's result, or the registry error it raised."""
    try:
        return call()
    except (RegistrationPaused, RegistryError) as exc:
        return exc


def _reattach(rid: str, *, holder: str, binding: str | None) -> Any:
    return _attempt(
        lambda: reg.reattach(rid, holder=holder, job=JOB, owner_binding_id=binding)
    )


def _assert_paused(
    probe: Probe, rid: str, reason: str, *, holder: str, binding: str | None
) -> None:
    """A pause carries the reason and leaves the registry exactly as it was."""
    before = _state()
    mints, emitted = len(probe.mints), len(probe.emitted)
    outcome = _reattach(rid, holder=holder, binding=binding)
    label = f"{rid} holder={holder} binding={binding}"
    assert probe.relaunches == [], f"{label}: relaunched {probe.relaunches!r}"
    assert isinstance(outcome, RegistrationPaused), f"{label}: got {outcome!r}"
    assert outcome.data == {"registration_id": rid, "reason": reason}, label
    assert outcome.retryable is _PAUSE_RETRYABLE[reason], label
    assert _state() == before, f"{label}: registry changed"
    assert len(probe.mints) == mints and len(probe.emitted) == emitted, label
    assert not reg.process_holds_driver_lock(rid), f"{label}: driver lock claimed"
    assert not reg.is_driver_lock_held(rid), f"{label}: driver lock held"


def test_modules_under_test_come_from_this_tree() -> None:
    import cdp_ask.app

    tree = Path(__file__).resolve().parents[2]
    for module in (lifecycle, dormant, store, cdp_lane, cdp_ask.app):
        assert Path(module.__file__).resolve().is_relative_to(tree), module.__file__


# --------------------------------------------------------------------------- #
# R1-R6: seeded rows, fake /proc
# --------------------------------------------------------------------------- #
def test_explicit_id_recovers_original_with_binding(
    probe: Probe, fake_proc: FakeProc
) -> None:
    fake_proc.set(4101, 777)
    seeded = _seed("R", pid=4101, ticks=777, holder="project-ask-111")
    rows_before = len(store.load_active())

    got = reg.reattach("R", holder="project-ask-222", job=JOB, owner_binding_id="ob-1")
    try:
        assert got.registration_id == "R" and got.port == seeded["port"]
        row = _row("R")
        # The same row comes back: its holder and owner record are not rewritten.
        assert row["holder"] == "project-ask-111" == got.holder
        assert row["custody"] == seeded["custody"]
        assert row["holder_pid"] == os.getpid()
        assert len(store.load_active()) == rows_before
        assert probe.mints == [] and probe.relaunches == []
        assert reg.process_holds_driver_lock("R")
        assert _journal_events() == ["reattach"]
        assert len(probe.emitted) == 1
    finally:
        reg._release_driver_lock("R")


def test_explicit_id_without_binding_pauses_protected_row(
    probe: Probe, fake_proc: FakeProc
) -> None:
    fake_proc.set(4102, 777)
    _seed("R", pid=4102, ticks=777, holder="project-ask-111")
    for holder, binding in (
        ("project-ask-222", None),
        ("project-ask-222", "ob-2"),
        ("project-ask-111", None),  # holder equality is not authority
    ):
        _assert_paused(probe, "R", "custody_owned", holder=holder, binding=binding)


def test_explicit_id_pauses_on_non_owned_retain_reasons(
    probe: Probe, fake_proc: FakeProc
) -> None:
    fake_proc.set(4103, 777)
    exit_elsewhere = {
        "cleanup_op_id": "c-1",
        "chrome_pid": 4103,
        "root_starttime_ticks": 778,
    }
    rows: dict[str, dict[str, Any]] = {
        "exit_unverified": {
            "custody": _custody(
                "exit_unverified", custody_state="exited", verified_exit=exit_elsewhere
            )
        },
        "cleanup_pending": {
            "custody": _custody("cleanup_pending", custody_state="cleanup_pending")
        },
        "transfer_pending": {
            "custody": _custody("transfer_pending", custody_state="transfer_pending")
        },
        "registration_unresolved": {"registration_readiness": "pending"},
        "state_unreadable": {"custody": _custody("state_unreadable", schema=2)},
    }
    for offset, (reason, fields) in enumerate(rows.items()):
        # Each row is active, has a live exact child and is asked for with its
        # own holder and binding, so only the retain reason can stop it.
        row = _seed(reason, pid=4103, ticks=777, port=19101 + offset, **fields)
        assert row["custody"]["owner_binding_id"] == "ob-1"
        assert custody_decision(row).reason == reason
    for reason in rows:
        _assert_paused(probe, reason, reason, holder="project-ask-111", binding="ob-1")


def test_explicit_id_requires_live_exact_child(
    probe: Probe, fake_proc: FakeProc, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(cdp_lane, "is_listening", lambda _p: True)
    fake_proc.set(4104, 778)  # the pid runs, with other start ticks
    _seed("other-ticks", pid=4104, ticks=777, port=19101)
    fake_proc.set(4105, 777)
    fake_proc.remove(4105)  # the pid is gone and no exit was recorded
    _seed("pid-gone", pid=4105, ticks=777, port=19102)
    fake_proc.garble(4106)  # unreadable: "unknown" is not alive
    _seed("unknown", pid=4106, ticks=777, port=19103)
    for rid in ("other-ticks", "pid-gone", "unknown"):
        assert not lifecycle.exact_child_alive(_row(rid))
        _assert_paused(
            probe, rid, "custody_owned", holder="project-ask-111", binding="ob-1"
        )


def test_explicit_id_legacy_row_keeps_holder_contract(probe: Probe) -> None:
    _seed("L", pid=4107, ticks=None, holder="h-legacy", custody=None)
    assert custody_decision(_row("L")).reason == "unprotected"

    got = _reattach("L", holder="h-legacy", binding="x")
    try:
        assert not isinstance(got, Exception), f"equal holder was refused: {got!r}"
        assert got.registration_id == "L" and _row("L")["holder_pid"] == os.getpid()
        other = _reattach("L", holder="h-other", binding="x")
        assert isinstance(other, RegistryError) and "holder mismatch" in str(other)
    finally:
        reg._release_driver_lock("L")
    assert probe.mints == [] and probe.relaunches == []


def test_explicit_id_dormant_protected_pauses(
    probe: Probe, fake_proc: FakeProc
) -> None:
    fake_proc.set(4108, 777)
    # Labeled setup: P-W produces no owned dormant row.
    _seed("D", pid=4108, ticks=777, status="dormant", holder="h-old")
    for holder, binding in (("h-old", "ob-1"), ("h-new", "ob-1"), ("h-old", "ob-2")):
        _assert_paused(probe, "D", "custody_owned", holder=holder, binding=binding)
    assert probe.relaunches == []


# --------------------------------------------------------------------------- #
# R14-R16: real children, real /proc
# --------------------------------------------------------------------------- #
def test_recover_with_binding_returned_by_owner_writer(
    sup: Supervisor, probe: Probe
) -> None:
    seat = reg.register_lane(
        holder="project-ask-111",
        purpose="ask",
        launch_chrome=sup.launch,
        is_listening=lambda _p: False,
        job=CustodyJob.registry_cli(),
    )
    rid = seat.registration_id
    reg._release_driver_lock(rid)  # the first process is gone
    pid = _row(rid)["chrome_pid"]
    assert sup.alive(pid) and len(probe.mints) == 1
    rows_before = len(store.load_active())

    # The binding the owner writer returned is passed on exactly as received.
    got = _attempt(
        lambda: reg.reattach(
            rid,
            holder="project-ask-222",
            job=CustodyJob.registry_cli(),
            owner_binding_id=seat.owner_binding_id,
        )
    )
    try:
        assert not isinstance(got, Exception), f"recovery refused: {got!r}"
        assert got.registration_id == rid and got.cdp_url == seat.cdp_url
        assert seat.owner_binding_id == _row(rid)["custody"]["owner_binding_id"]
        assert _row(rid)["custody"]["job_authority"] == "registry_cli"
        assert _row(rid)["holder"] == "project-ask-111"
        assert _row(rid)["holder_pid"] == os.getpid()
        assert len(probe.mints) == 1 and len(store.load_active()) == rows_before
        assert probe.relaunches == [] and sup.alive(pid)
    finally:
        reg._release_driver_lock(rid)


def _refuse_signal(_pid: int) -> None:
    raise PermissionError("signal refused by test seam")


def test_explicit_id_outcome_for_every_status(
    sup: Supervisor, probe: Probe, monkeypatch: pytest.MonkeyPatch
) -> None:
    from cdp_ask.app import create_app
    from cdp_ask.execution_store import ExecutionStore
    from fastapi.testclient import TestClient

    from claude_bundles import project_ask_abort

    client = TestClient(create_app(store=ExecutionStore()))

    # O8a: retained by P-W's real park fallback, child alive and tracked.
    parked = _register(sup, purpose="operator-proxy")
    reg.bind_session_address(
        parked.registration_id, chat_url="https://claude.ai/cowork/cse_pr_o8a"
    )
    with monkeypatch.context() as scoped:
        scoped.setattr(cdp_lane, "SIGNAL_CHILD", _refuse_signal)
        project_ask_abort.deregister_on_exit(parked, purpose="operator-proxy")
    parked_row = _row(parked.registration_id)
    assert parked_row["status"] == "retained"
    assert parked_row["custody"]["custody_state"] == "owned"
    assert sup.alive(parked_row["chrome_pid"])

    # O8b: orphaned_alive from a real error release.
    orphan = _register(sup)
    reg.deregister_lane(orphan.registration_id, reason="probe_failed")
    orphan_row = _row(orphan.registration_id)
    assert orphan_row["status"] == "orphaned_alive"
    assert sup.alive(orphan_row["chrome_pid"])

    # O11: released by a real kill, with the exact exit recorded.
    gone = _register(sup)
    gone_pid = _row(gone.registration_id)["chrome_pid"]
    reg.deregister_lane(gone.registration_id, kill=True)
    assert sup.wait_exit(gone_pid)
    gone_row = _row(gone.registration_id)
    assert gone_row["status"] == "released"
    assert custody_decision(gone_row).reason == "verified_exit"

    # Labeled setup for the seeded rows: one live child they all name.
    anchor = sup.launch(0, sup.root / "anchor-profile")
    ticks = cdp_lane._read_starttime_ticks(anchor)
    assert isinstance(ticks, int) and sup.alive(anchor)
    for offset, status in enumerate(
        ("released", "orphaned_retry", "allocating", "tab")
    ):
        _seed(
            f"o10-{status}", pid=anchor, ticks=ticks, status=status, port=19105 + offset
        )
    _seed(
        "o2-unreadable",
        pid=anchor,
        ticks=ticks,
        port=19109,
        custody=_custody("o2-unreadable", schema=2),
    )
    _seed(
        "o3-exit-unverified",
        pid=anchor,
        ticks=ticks,
        port=19104,
        custody=_custody(
            "o3-exit-unverified",
            custody_state="exited",
            verified_exit={
                "cleanup_op_id": "c-1",
                "chrome_pid": anchor,
                "root_starttime_ticks": ticks + 1,
            },
        ),
    )

    # (label, registration, binding presented, expected outcome)
    cases: list[tuple[str, str, str | None, str]] = [
        ("O8a", parked.registration_id, parked.owner_binding_id, "custody_owned"),
        ("O8b", orphan.registration_id, orphan.owner_binding_id, "custody_owned"),
        ("O5", parked.registration_id, "ob-2", "custody_owned"),
        ("O10-released", "o10-released", "ob-1", "custody_owned"),
        ("O10-orphaned_retry", "o10-orphaned_retry", "ob-1", "custody_owned"),
        ("O10-allocating", "o10-allocating", "ob-1", "custody_owned"),
        ("O10-tab", "o10-tab", "ob-1", "custody_owned"),
        ("O2", "o2-unreadable", "ob-1", "state_unreadable"),
        ("O3", "o3-exit-unverified", "ob-1", "exit_unverified"),
        (
            "O11",
            gone.registration_id,
            gone.owner_binding_id,
            "refused:registration exited",
        ),
        ("O1", "no-such-registration", "ob-1", "refused:unknown registration_id"),
    ]
    for label, rid, binding, expected in cases:
        stored = store.load_active().get(rid)
        if label in ("O8a", "O8b", "O5") or label.startswith("O10"):
            assert lifecycle.exact_child_alive(stored), f"{label}: child not alive"
        holder = stored["holder"] if stored else "project-ask-111"
        before = _state()
        mints, emitted = len(probe.mints), len(probe.emitted)

        direct = _reattach(rid, holder=holder, binding=binding)
        resp = client.post(
            "/v1/project-ask/reattach-house",
            json={
                "purpose": "ask",
                "registration_id": rid,
                "owner_binding_id": binding,
            },
        )
        body = resp.json()

        if expected.startswith("refused:"):
            needle = expected.removeprefix("refused:")
            assert isinstance(direct, RegistryError), f"{label}: got {direct!r}"
            assert needle in str(direct), f"{label}: {direct!r}"
            assert (resp.status_code, body.get("code")) == (409, "reattach_refused"), (
                f"{label}: {resp.status_code} {body!r}"
            )
            assert needle in body["message"], f"{label}: {body!r}"
        else:
            assert isinstance(direct, RegistrationPaused), f"{label}: got {direct!r}"
            assert direct.data == {"registration_id": rid, "reason": expected}, label
            assert resp.status_code == 409, f"{label}: {resp.status_code} {body!r}"
            assert body == {
                "code": "registration_paused",
                "message": "registration paused",
                "source": "rpc",
                "retryable": _PAUSE_RETRYABLE[expected],
                "data": {"registration_id": rid, "reason": expected},
            }, f"{label}: {body!r}"
        assert _state() == before, f"{label}: registry changed"
        assert len(probe.mints) == mints, f"{label}: minted"
        assert len(probe.emitted) == emitted, f"{label}: emitted"
        assert probe.relaunches == [], f"{label}: relaunched"
        assert not reg.process_holds_driver_lock(rid), f"{label}: lock claimed"
        assert not reg.is_driver_lock_held(rid), f"{label}: lock held"
    assert sup.alive(anchor) and sup.alive(parked_row["chrome_pid"])


def test_explicit_id_never_observes_stopping_row(
    sup: Supervisor, probe: Probe, monkeypatch: pytest.MonkeyPatch
) -> None:
    from cdp_ask.app import create_app
    from cdp_ask.execution_store import ExecutionStore
    from fastapi.testclient import TestClient

    sup.code = _TERM_DELAY  # the child exits 0.5 s after SIGTERM
    seat = _register(sup, job=CustodyJob.registry_cli())
    rid, binding = seat.registration_id, seat.owner_binding_id
    pid = _row(rid)["chrome_pid"]
    assert binding and sup.alive(pid)

    # Process B: imports, reports its tree, then waits for the go line.
    racer = subprocess.Popen(
        [sys.executable, "-c", _RACER, str(sup.root), rid, binding],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
        env={**os.environ, "PYTHONPATH": os.pathsep.join(p for p in sys.path if p)},
    )
    sup.adopt(racer)
    assert racer.stdin is not None and racer.stdout is not None
    ready = racer.stdout.readline().split(maxsplit=1)
    assert ready[0] == "ready"
    assert Path(ready[1].strip()).resolve() == Path(lifecycle.__file__).resolve()

    def _term_then_release_racer(target: int) -> None:
        # TERM only. B's reattach starts now, inside A's exit confirm.
        os.killpg(cdp_lane.owned_process_group(target), signal.SIGTERM)
        racer.stdin.write("go\n")
        racer.stdin.flush()

    monkeypatch.setattr(cdp_lane, "SIGNAL_CHILD", _term_then_release_racer)
    reg.detach(rid, reason="pr_test")  # process A: stop, confirm, record, pop
    monkeypatch.setattr(cdp_lane, "SIGNAL_CHILD", None)
    assert sup.wait_exit(pid)
    assert rid not in store.load_active()

    answer, _ = racer.communicate(timeout=20)
    lines = answer.splitlines()
    # B never got R: it waited out the stop and then found the row gone.
    assert lines[0] == "unknown-id", f"racing reattach answered {lines!r}"
    assert float(lines[1].split()[1]) >= 0.3, f"racer did not wait: {lines!r}"

    resp = TestClient(create_app(store=ExecutionStore())).post(
        "/v1/project-ask/reattach-house",
        json={"purpose": "ask", "registration_id": rid, "owner_binding_id": binding},
    )
    assert (resp.status_code, resp.json().get("code")) == (409, "reattach_refused")
    assert len(probe.mints) == 1 and probe.relaunches == []
