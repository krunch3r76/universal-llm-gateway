"""P-W owner writer (W1) and verified-exit writer (W2): R6 selectors W1a-W2l, WP, H.

Every case runs the real lock, journal, store, activation and custody decision
on a private registry and the real ``/proc``. Each row's browser is one inert
child owned by ``Supervisor``; an exit is witnessed only by its ``wait``.
"Labeled setup" marks a direct store write that stands in for another actor.
"""

from __future__ import annotations

import contextlib
import copy
import json
import os
import shutil
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from claude_bundles import cdp_lane, cdp_lane_reaper
from claude_bundles import cdp_registry as reg
from claude_bundles import cdp_registry_store as store
from claude_bundles.cdp_registry import custody_write, dormant, hygiene, lifecycle
from claude_bundles.cdp_registry.custody import RegistrationPaused, custody_decision
from claude_bundles.cdp_registry.custody_write import CustodyJob, exact_child_state
from claude_bundles.cdp_registry.hygiene import _pid_alive as _real_pid_alive
from claude_bundles.cdp_registry.models import (
    RegistryError,
    SeatContended,
    _row_to_registration,
)

pytestmark = pytest.mark.offline

# Captured at import, before the package's autouse recorder replaces them.
_REAL_KILL = os.kill
_REAL_KILLPG = os.killpg

JOB = CustodyJob("service_execution", "e-1")
_INERT = [sys.executable, "-c", "import time; time.sleep(600)"]
_TERM_IGNORE = (
    "import signal,time;signal.signal(signal.SIGTERM, signal.SIG_IGN);"
    "print('ready', flush=True);time.sleep(600)"
)
_TERM_DELAY = (
    "import os,signal,time\n"
    "def _h(*_a):\n    time.sleep(1.0)\n    os._exit(0)\n"
    "signal.signal(signal.SIGTERM, _h)\n"
    "print('ready', flush=True)\ntime.sleep(600)\n"
)


class Supervisor:
    """Owns the inert children; ``wait`` is the only exit witness."""

    def __init__(self) -> None:
        self.children: dict[int, subprocess.Popen[str]] = {}
        self.stray: list[tuple[str, int, int]] = []
        self.code: str | None = None
        self.new_session = True

    def launch(self, port: int, profile: Path) -> int:
        profile.mkdir(parents=True, exist_ok=True)
        argv = _INERT if self.code is None else [sys.executable, "-c", self.code]
        return self.adopt(
            subprocess.Popen(
                argv,
                stdout=subprocess.PIPE if self.code else subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                text=True,
                start_new_session=self.new_session,
                close_fds=True,
            ),
            ready=self.code is not None,
        )

    def adopt(self, child: subprocess.Popen[str], *, ready: bool = False) -> int:
        if ready:
            assert child.stdout is not None
            assert child.stdout.readline().strip() == "ready"
        self.children[child.pid] = child
        return child.pid

    def alive(self, pid: int) -> bool:
        return self.children[pid].poll() is None

    def wait_exit(self, pid: int, timeout: float = 5.0) -> bool:
        try:
            self.children[pid].wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            return False
        return True

    def kill(self, pid: int) -> None:
        with contextlib.suppress(ProcessLookupError):
            _REAL_KILL(pid, signal.SIGKILL)
        self.children[pid].wait(timeout=5)

    def cleanup(self) -> None:
        for child in self.children.values():
            if child.poll() is None:
                with contextlib.suppress(ProcessLookupError, PermissionError):
                    _REAL_KILL(child.pid, signal.SIGKILL)
            with contextlib.suppress(subprocess.TimeoutExpired):
                child.wait(timeout=5)


@pytest.fixture
def sup(g1_registry_isolation, monkeypatch: pytest.MonkeyPatch):
    """Private registry with real pid liveness and one child supervisor.

    The package's autouse recorder turns ``os.kill`` / ``os.killpg`` into
    no-ops. Here they deliver again, but only to the supervisor's own
    children (and the harmless signal-0 probe); anything else is recorded in
    ``stray`` and never sent, so no case can signal the host.
    """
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
    yield supervisor
    supervisor.cleanup()
    assert supervisor.stray == [], "a case tried to signal a process it does not own"


@pytest.fixture
def killpg_spy(
    sup: Supervisor, monkeypatch: pytest.MonkeyPatch
) -> list[tuple[int, int]]:
    """Passive ``os.killpg`` wrapper: records every group signal, then sends it."""
    calls: list[tuple[int, int]] = []
    real = os.killpg

    def _spy(pgid: int, sig: int) -> None:
        calls.append((pgid, sig))
        real(pgid, sig)

    monkeypatch.setattr(os, "killpg", _spy)
    return calls


@pytest.fixture
def settle_spy(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    calls: list[dict[str, Any]] = []
    real = custody_write.settle_exact_exit

    def _spy(active, registration_id, *, stop, site):
        outcome = real(active, registration_id, stop=stop, site=site)
        calls.append(
            {"rid": registration_id, "stop": stop, "site": site, "outcome": outcome}
        )
        return outcome

    monkeypatch.setattr(custody_write, "settle_exact_exit", _spy)
    return calls


def _register(sup: Supervisor, *, job: CustodyJob | None = JOB, **kwargs: Any):
    row = reg.register_lane(
        holder=kwargs.pop("holder", "pw-test"),
        purpose=kwargs.pop("purpose", "ask"),
        launch_chrome=sup.launch,
        is_listening=lambda _p: False,
        job=job,
        **kwargs,
    )
    # register_lane claims the driver flock; these rows have no attached driver.
    reg._release_driver_lock(row.registration_id)
    return row


def _row(rid: str) -> dict[str, Any]:
    return store.load_active()[rid]


def _patch_row(rid: str, **fields: Any) -> None:
    """Labeled setup: write fields onto a stored row under the real lock."""
    with store.ports_lock():
        active = store.load_active()
        active[rid] = {**active[rid], **fields}
        store.write_active(active)


def _seed_row(rid: str, row: dict[str, Any]) -> None:
    """Labeled setup: add a whole row under the real lock."""
    with store.ports_lock():
        active = store.load_active()
        active[rid] = row
        store.write_active(active)


def _journal() -> list[dict[str, Any]]:
    if not store.REGISTRY_LOG.exists():
        return []
    return [
        json.loads(line)
        for line in store.REGISTRY_LOG.read_text().splitlines()
        if line.strip()
    ]


def _kinds(rid: str) -> list[str]:
    return [rec["event"] for rec in _journal() if rec.get("registration_id") == rid]


def _exact_exit(row_or_line: dict[str, Any], pid: int, ticks: int) -> bool:
    exit_rec = (row_or_line.get("custody") or {}).get("verified_exit") or {}
    return (
        (row_or_line.get("custody") or {}).get("custody_state") == "exited"
        and exit_rec.get("chrome_pid") == pid
        and exit_rec.get("root_starttime_ticks") == ticks
        and bool(exit_rec.get("cleanup_op_id"))
    )


def _refuse_signal(_pid: int) -> None:
    raise PermissionError("signal refused by test seam")


# --------------------------------------------------------------------------- #
# W1: owner writer
# --------------------------------------------------------------------------- #
def test_publish_active_writes_owned_custody(
    sup: Supervisor, monkeypatch: pytest.MonkeyPatch
) -> None:
    payloads: list[dict[str, Any]] = []
    real_write = store.write_active

    def _recording_write(active: dict[str, Any]) -> None:
        payloads.append(copy.deepcopy(active))
        real_write(active)

    monkeypatch.setattr(store, "write_active", _recording_write)
    first = _register(sup)
    second = _register(sup)
    rid = first.registration_id

    published = [p[rid] for p in payloads if p.get(rid, {}).get("status") == "active"]
    assert published, "no write_active payload published the row active"
    custody = published[0]["custody"]
    # The very first payload that says ``active`` already holds the owner record.
    assert custody == {
        "schema": 1,
        "registration_id": rid,
        "job_authority": "service_execution",
        "job_id": "e-1",
        "owner_binding_id": custody["owner_binding_id"],
        "owner_epoch": 1,
        "owner_ref": "pw-test",
        "proof_digest": None,
        "admission_op_id": None,
        "request_fingerprint": None,
        "custody_state": "owned",
    }
    binding = custody["owner_binding_id"]
    assert len(binding) == 32 and int(binding, 16) >= 0 and binding != rid
    assert binding != _row(second.registration_id)["custody"]["owner_binding_id"]
    assert "custody_job" not in published[0]
    assert published[0]["chrome_pid"] in sup.children
    assert isinstance(published[0]["root_starttime_ticks"], int)

    lines = [rec for rec in _journal() if rec.get("registration_id") == rid]
    assert [rec["event"] for rec in lines] == ["allocating", "register"]
    assert lines[1]["custody"] == custody
    decision = custody_decision(_row(rid))
    assert (decision.retain, decision.reason) == (True, "custody_owned")


def test_publish_active_skips_custody_without_exact_identity_or_job(
    sup: Supervisor, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    rids: list[str] = []
    no_launch = reg.register_lane(
        holder="pw-test", purpose="ask", launch=False, job=JOB
    )
    rids.append(no_launch.registration_id)
    assert no_launch.owner_binding_id is None

    empty_proc = tmp_path / "empty-proc"
    empty_proc.mkdir()
    monkeypatch.setattr(cdp_lane, "PROC_ROOT", empty_proc)
    no_ticks = _register(sup)
    monkeypatch.setattr(cdp_lane, "PROC_ROOT", None)
    rids.append(no_ticks.registration_id)
    assert _row(no_ticks.registration_id)["root_starttime_ticks"] is None

    jobless = _register(sup, job=None)
    rids.append(jobless.registration_id)
    assert _row(jobless.registration_id)["chrome_pid"] in sup.children

    # reattach-house's mint: the real route, real register_lane, supervised child.
    from cdp_ask.app import create_app
    from cdp_ask.execution_store import ExecutionStore
    from fastapi.testclient import TestClient

    monkeypatch.setattr(cdp_lane, "_launch_chrome", sup.launch)
    client = TestClient(create_app(store=ExecutionStore()))
    resp = client.post("/v1/project-ask/reattach-house", json={"purpose": "ask"})
    assert resp.status_code == 200, resp.text
    assert resp.json()["reattached"] is False
    rids.append(resp.json()["registration_id"])
    assert "owner_binding_id" not in resp.json()

    for rid in rids:
        row = _row(rid)
        assert row["status"] == "active"
        assert "custody" not in row and "custody_job" not in row
        decision = custody_decision(row)
        assert (decision.retain, decision.reason) == (False, "unprotected")


def test_reserve_refuses_reuse_over_retained_custody(sup: Supervisor) -> None:
    url = "https://claude.ai/cowork/cse_pw_w1c_{}"
    owned = _register(sup)
    unverified = _register(sup)
    exact = _register(sup)
    for index, seat in enumerate((owned, unverified, exact)):
        reg.bind_session_address(seat.registration_id, chat_url=url.format(index))
    # Labeled setup: P-W itself never produces an owned or unverified dormant row.
    _patch_row(owned.registration_id, status="dormant", dormant_at=time.time())
    stale = _row(unverified.registration_id)
    _patch_row(
        unverified.registration_id,
        status="dormant",
        dormant_at=time.time(),
        custody={
            **stale["custody"],
            "custody_state": "exited",
            "verified_exit": {
                "cleanup_op_id": "op-other",
                "chrome_pid": stale["chrome_pid"],
                "root_starttime_ticks": stale["root_starttime_ticks"] + 1,
            },
        },
    )
    assert reg.make_dormant(exact.registration_id) is not None  # real W2 exit

    for seat in (owned, unverified):
        before = store.ACTIVE_JSON.read_bytes()
        lines_before = len(_journal())
        with pytest.raises(SeatContended) as info:
            reg.relaunch_dormant(
                seat.registration_id,
                launch_chrome=sup.launch,
                is_listening=lambda _p: False,
                job=JOB,
            )
        assert info.value.data == {
            "depth": "reserve_custody",
            "registration_id": seat.registration_id,
        }
        assert store.ACTIVE_JSON.read_bytes() == before
        assert len(_journal()) == lines_before  # no ``allocating`` line

    old_binding = _row(exact.registration_id)["custody"]["owner_binding_id"]
    relaunched = reg.relaunch_dormant(
        exact.registration_id,
        launch_chrome=sup.launch,
        is_listening=lambda _p: False,
        job=CustodyJob("service_execution", "e-2"),
    )
    new_custody = _row(exact.registration_id)["custody"]
    assert new_custody["custody_state"] == "owned"
    assert new_custody["job_id"] == "e-2"
    assert new_custody["owner_binding_id"] != old_binding
    assert relaunched.owner_binding_id == new_custody["owner_binding_id"]

    # (ii) D4: the account-suffix supersede never drops a retained custody row.
    suffix = "account-pw"
    kept = {**_row(owned.registration_id), "profile_suffix": suffix}
    legacy = {k: v for k, v in kept.items() if k != "custody"} | {
        "registration_id": "legacy-acct"
    }
    with store.ports_lock():
        active = store.load_active()
        active[owned.registration_id] = kept
        active["legacy-acct"] = legacy
        lifecycle._supersede_stale_account_row(active, suffix, lambda _p: False)
    assert owned.registration_id in active
    assert "legacy-acct" not in active  # control: the legacy row is still dropped


def test_minting_caller_receives_owner_binding(sup: Supervisor) -> None:
    minted = _register(sup)
    row = _row(minted.registration_id)
    assert minted.owner_binding_id == row["custody"]["owner_binding_id"]
    assert _register(sup, job=None).owner_binding_id is None

    # No other reader of the row hands the binding out.
    assert _row_to_registration(row).owner_binding_id is None
    assert all(r.owner_binding_id is None for r in reg.list_active())
    from claude_bundles import cdp_orphans
    from claude_bundles import cdp_registry_events as events

    assert all(
        d["owner_binding_id"] is None for d in cdp_orphans.registered_lane_dicts()
    )
    payload = events.cdp_port_registered(minted).payload
    assert minted.owner_binding_id not in json.dumps(payload)

    reg.bind_session_address(
        minted.registration_id, chat_url="https://claude.ai/cowork/cse_pw_w1d"
    )
    assert reg.make_dormant(minted.registration_id) is not None
    relaunched = reg.relaunch_dormant(
        minted.registration_id,
        launch_chrome=sup.launch,
        is_listening=lambda _p: False,
        job=JOB,
    )
    assert relaunched.owner_binding_id is not None
    assert relaunched.owner_binding_id != minted.owner_binding_id
    assert (
        relaunched.owner_binding_id
        == _row(minted.registration_id)["custody"]["owner_binding_id"]
    )


# --------------------------------------------------------------------------- #
# W2: verified-exit writer
# --------------------------------------------------------------------------- #
def test_exact_child_state_classifies_exit(
    sup: Supervisor, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    import socket

    def _no_socket(*_a: Any, **_k: Any) -> None:
        raise AssertionError("exact_child_state must not open a socket")

    monkeypatch.setattr(socket, "socket", _no_socket)

    pid = sup.launch(0, tmp_path / "p")
    ticks = cdp_lane._read_starttime_ticks(pid)
    assert isinstance(ticks, int)
    assert exact_child_state(pid, ticks) == "alive"
    assert exact_child_state(pid, ticks + 1) == "exited"
    os.kill(pid, signal.SIGKILL)
    deadline = time.monotonic() + 5
    while exact_child_state(pid, ticks) == "alive" and time.monotonic() < deadline:
        time.sleep(0.01)
    assert exact_child_state(pid, ticks) == "exited"  # zombie: state Z, not reaped
    assert sup.wait_exit(pid)
    assert exact_child_state(pid, ticks) == "exited"  # absent

    proc = tmp_path / "proc"

    def _stat(fake_pid: int, text: str) -> None:
        (proc / str(fake_pid)).mkdir(parents=True)
        (proc / str(fake_pid) / "stat").write_text(text)

    tail = " ".join(["0"] * 16)
    _stat(500, f"500 (a b) c) S 1 2 {tail} 777 0 0\n")
    _stat(501, f"501 (zed) Z 1 2 {tail} 777 0 0\n")
    _stat(502, "502 (short) S 1 2\n")
    _stat(503, f"503 (hidden) S 1 2 {tail} 777 0 0\n")
    (proc / "503" / "stat").chmod(0)
    (proc / "504" / "stat").mkdir(parents=True)
    assert exact_child_state(500, 777, proc_root=proc) == "alive"
    assert exact_child_state(500, 778, proc_root=proc) == "exited"
    assert exact_child_state(501, 777, proc_root=proc) == "exited"
    assert exact_child_state(502, 777, proc_root=proc) == "unknown"
    assert exact_child_state(503, 777, proc_root=proc) == "unknown"
    assert exact_child_state(504, 777, proc_root=proc) == "unknown"
    assert exact_child_state(505, 777, proc_root=proc) == "exited"
    assert exact_child_state(None, 777, proc_root=proc) == "unknown"
    assert exact_child_state(500, None, proc_root=proc) == "unknown"
    # The whitespace-split reader misreads the same line, which is why W2 has its own.
    assert cdp_lane._read_starttime_ticks(500, proc_root=proc) != 777


def test_detach_releases_only_after_verified_exit(sup: Supervisor) -> None:
    seat = _register(sup)
    rid = seat.registration_id
    row = _row(rid)
    pid, ticks = row["chrome_pid"], row["root_starttime_ticks"]
    profile = Path(row["profile"])
    assert sup.alive(pid) and profile.exists()

    result = reg.detach(rid, reason="pw_test")

    assert sup.wait_exit(pid)
    assert rid not in store.load_active()
    assert result["profile_reclaim"] == "success" and not profile.exists()
    kinds = _kinds(rid)
    assert kinds.index("custody_exited") < kinds.index("detached")
    detached = next(rec for rec in _journal() if rec["event"] == "detached")
    assert _exact_exit(detached, pid, ticks)
    exited = next(rec for rec in _journal() if rec["event"] == "custody_exited")
    assert exited["site"] == "detach"
    assert exited["owner_binding_id"] == seat.owner_binding_id


def test_unconfirmed_stop_retains_row(
    sup: Supervisor, monkeypatch: pytest.MonkeyPatch
) -> None:
    sup.code = _TERM_IGNORE
    seat = _register(sup)
    rid = seat.registration_id
    pid = _row(rid)["chrome_pid"]
    profile = Path(_row(rid)["profile"])
    port_kills: list[int] = []
    monkeypatch.setattr(reg, "_kill_listener", port_kills.append)
    monkeypatch.setattr(custody_write, "EXIT_CONFIRM_S", 0.3)

    def _term_only(target: int) -> None:
        os.killpg(cdp_lane.owned_process_group(target), signal.SIGTERM)

    def _unknown(*_a: Any, **_k: Any) -> str:
        return "unknown"

    conditions: dict[str, Any] = {
        "signal_refused": lambda m: m.setattr(cdp_lane, "SIGNAL_CHILD", _refuse_signal),
        "kill_dropped": lambda m: m.setattr(cdp_lane, "SIGNAL_CHILD", _term_only),
        "env_off": lambda m: m.setenv("ULG_CDP_VERIFIED_STOP", "0"),
        "probe_unknown": lambda m: m.setattr(
            custody_write, "exact_child_state", _unknown
        ),
    }
    for name, arm in conditions.items():
        with monkeypatch.context() as scoped:
            arm(scoped)
            before = store.ACTIVE_JSON.read_bytes()
            lines_before = len(_journal())
            reg.deregister_lane(rid, kill=True)  # V2: returns, writes nothing
            with pytest.raises(RegistrationPaused) as info:  # V3
                reg.detach(rid, reason="pw_test")
            assert info.value.data == {
                "registration_id": rid,
                "reason": "custody_owned",
            }
            assert store.ACTIVE_JSON.read_bytes() == before, name
            assert len(_journal()) == lines_before, name
            assert sup.alive(pid), name
            assert profile.exists(), name
    assert port_kills == []
    assert _row(rid)["custody"]["custody_state"] == "owned"


def test_exit_paths_route_through_one_writer(
    sup: Supervisor,
    settle_spy: list[dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from cdp_ask.app import create_app
    from cdp_ask.execution_store import ExecutionStore

    from claude_bundles import project_ask_abort
    from scripts.cortex import cdp_registry_cli

    execution_store = ExecutionStore()
    create_app(store=execution_store)
    monkeypatch.setattr(
        project_ask_abort,
        "bounded_stop_via_cdp",
        lambda *_a, **_k: SimpleNamespace(
            probe_ok=True, has_stop=False, click_failed=False
        ),
    )

    def _abort(seat: Any) -> None:
        monkeypatch.setattr(project_ask_abort, "_ABORT_DONE", False)
        project_ask_abort.abort_cleanup(seat, purpose="ask")

    paths: dict[str, Any] = {
        "deregister_lane": lambda seat: reg.deregister_lane(
            seat.registration_id, kill=True
        ),
        "deregister_on_exit": lambda seat: project_ask_abort.deregister_on_exit(
            seat, purpose="ask"
        ),
        "abort_cleanup": _abort,
        "cli_deregister_kill": lambda seat: cdp_registry_cli.main(
            ["deregister", "--registration-id", seat.registration_id, "--kill"]
        ),
        "execution_store": lambda seat: execution_store._deregister(
            seat.registration_id
        ),
    }
    for name, run in paths.items():
        seat = _register(sup)
        rid = seat.registration_id
        row = _row(rid)
        pid, ticks = row["chrome_pid"], row["root_starttime_ticks"]
        run(seat)
        stops = [c for c in settle_spy if c["rid"] == rid and c["stop"]]
        assert [c["outcome"] for c in stops] == ["exited"], name
        assert stops[0]["site"] == "deregister", name
        assert sup.wait_exit(pid), name
        line = next(
            rec
            for rec in _journal()
            if rec["event"] == "deregister" and rec.get("registration_id") == rid
        )
        assert line["status"] == "released" and _exact_exit(line, pid, ticks), name

    # V1: a second kill on the now-released row goes through the same writer.
    seat = _register(sup)
    rid = seat.registration_id
    reg.deregister_lane(rid, kill=True)
    reg.deregister_lane(rid, kill=True)
    stops = [c for c in settle_spy if c["rid"] == rid and c["stop"]]
    assert [c["outcome"] for c in stops] == ["exited", "exited"]
    assert _kinds(rid).count("custody_exited") == 1
    capsys.readouterr()


def test_stop_to_record_is_one_lock_acquisition(
    sup: Supervisor, monkeypatch: pytest.MonkeyPatch
) -> None:
    # (i) W2 opens no lock: it finishes while the test holds the only one.
    first = _register(sup)
    opened: list[int] = []
    real_lock = store.ports_lock

    def _counting_lock():
        opened.append(1)
        return real_lock()

    outcome: list[str] = []
    with real_lock():
        active = store.load_active()
        monkeypatch.setattr(store, "ports_lock", _counting_lock)
        worker = threading.Thread(
            target=lambda: outcome.append(
                custody_write.settle_exact_exit(
                    active, first.registration_id, stop=True, site="detach"
                )
            )
        )
        worker.start()
        worker.join(timeout=5)
        assert not worker.is_alive()
        monkeypatch.setattr(store, "ports_lock", real_lock)
    assert outcome == ["exited"] and opened == []

    # (ii) Another process cannot see the row between the stop and the record.
    sup.code = _TERM_DELAY
    second = _register(sup)
    rid = second.registration_id
    pid = _row(rid)["chrome_pid"]
    script = (
        "import sys, time\n"
        "from pathlib import Path\n"
        "from claude_bundles import cdp_registry as reg\n"
        "from claude_bundles import cdp_registry_store as store\n"
        "root = Path(sys.argv[1])\n"
        "for mod in (store, reg):\n"
        "    mod.REGISTRY_DIR = root\n"
        "    mod.REGISTRY_LOG = root / 'registry.jsonl'\n"
        "    mod.ACTIVE_JSON = root / 'active.json'\n"
        "    mod.PORTS_LOCK = root / 'ports.lock'\n"
        "    mod.REGISTRATIONS_DIR = root / 'registrations'\n"
        "print('ready', flush=True)\n"
        "try:\n"
        "    reg.reattach(sys.argv[2], holder='pw-test', job=None)\n"
        "    print('got-row', flush=True)\n"
        "except reg.RegistryError as exc:\n"
        "    print('unknown-id' if 'unknown registration_id' in str(exc) "
        "else 'error ' + str(exc), flush=True)\n"
    )
    other: list[subprocess.Popen[str]] = []

    def _term_then_race(target: int) -> None:
        os.killpg(cdp_lane.owned_process_group(target), signal.SIGTERM)
        proc = subprocess.Popen(
            [sys.executable, "-c", script, str(sup.root), rid],
            stdout=subprocess.PIPE,
            text=True,
            env={**os.environ, "PYTHONPATH": os.pathsep.join(p for p in sys.path if p)},
        )
        assert proc.stdout is not None
        assert proc.stdout.readline().strip() == "ready"
        other.append(proc)

    monkeypatch.setattr(cdp_lane, "SIGNAL_CHILD", _term_then_race)
    assert sup.alive(pid)
    reg.detach(rid, reason="pw_test")
    monkeypatch.setattr(cdp_lane, "SIGNAL_CHILD", None)
    assert sup.wait_exit(pid)
    answer, _ = other[0].communicate(timeout=20)
    # The racing reattach started mid-confirm and still never saw the row.
    assert answer.strip() == "unknown-id"

    # (iii) A refused stop returns after one probe, without the confirm wait.
    sup.code = None
    third = _register(sup)
    probes: list[int] = []
    real_probe = custody_write.exact_child_state

    def _counting_probe(*args: Any, **kwargs: Any) -> str:
        probes.append(1)
        return real_probe(*args, **kwargs)

    monkeypatch.setattr(custody_write, "exact_child_state", _counting_probe)
    monkeypatch.setattr(cdp_lane, "SIGNAL_CHILD", _refuse_signal)
    with store.ports_lock():
        active = store.load_active()
        started = time.monotonic()
        result = custody_write.settle_exact_exit(
            active, third.registration_id, stop=True, site="detach"
        )
        elapsed = time.monotonic() - started
    assert result == "retained" and probes == [1] and elapsed < 0.1


def test_hygiene_records_exit_before_protected_set_and_reapers(
    sup: Supervisor,
    killpg_spy: list[tuple[int, int]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    emitted: list[Any] = []
    monkeypatch.setattr("claude_bundles.cdp_registry_events.emit", emitted.append)
    seats = {
        name: _register(sup)
        for name in ("dead", "dead_url", "live", "unknown", "orphan")
    }
    rid = {name: seat.registration_id for name, seat in seats.items()}
    pid = {name: _row(r)["chrome_pid"] for name, r in rid.items()}
    reg.bind_session_address(
        rid["dead_url"], chat_url="https://claude.ai/cowork/cse_pw_w2f"
    )
    reg.deregister_lane(rid["orphan"], reason="probe_failed")
    assert _row(rid["orphan"])["status"] == "orphaned_alive"
    for name in ("dead", "dead_url", "unknown", "orphan"):
        sup.kill(pid[name])  # the supervisor is the exit witness
    real_probe = custody_write.exact_child_state
    monkeypatch.setattr(
        custody_write,
        "exact_child_state",
        lambda p, t, **kw: "unknown" if p == pid["unknown"] else real_probe(p, t, **kw),
    )
    live_before = copy.deepcopy(_row(rid["live"]))
    unknown_before = copy.deepcopy(_row(rid["unknown"]))
    lines_before = len(_journal())
    killpg_spy.clear()

    reg.hygiene_reclaim_extended()

    assert killpg_spy == []  # the pass signals nobody
    new_lines = _journal()[lines_before:]

    def _events_for(name: str) -> list[str]:
        return [r["event"] for r in new_lines if r.get("registration_id") == rid[name]]

    # (i) dead, no URL: exit recorded, then released by the dead-Chrome branch.
    assert _events_for("dead")[:2] == ["custody_exited", "dead_chrome_reap"]
    exited = next(r for r in new_lines if r.get("registration_id") == rid["dead"])
    assert exited["site"] == "hygiene"
    assert store.load_active().get(rid["dead"], {}).get("status") in (None, "released")
    # (ii) dead with a URL: parked dormant, coordinates and exit kept.
    parked = _row(rid["dead_url"])
    assert parked["status"] == "dormant" and parked["chrome_pid"] == pid["dead_url"]
    assert _exact_exit(parked, pid["dead_url"], parked["root_starttime_ticks"])
    assert custody_decision(parked).reason == "verified_exit"
    # (iii) live and (iv) unknown: retained, untouched, no line.
    assert _row(rid["live"]) == live_before and sup.alive(pid["live"])
    assert _row(rid["unknown"]) == unknown_before
    assert _events_for("live") == [] and _events_for("unknown") == []
    # (v) orphaned row with a dead child: released by the reaper in this same pass.
    assert _events_for("orphan")[0] == "custody_exited"
    reaped = [
        e
        for e in emitted
        if getattr(e, "signal", "") == "cdp.port.orphaned_alive_reaped"
        and e.payload.get("registration_id") == rid["orphan"]
    ]
    assert len(reaped) == 1 and reaped[0].payload.get("trigger") == "dead"
    assert store.load_active().get(rid["orphan"], {}).get("status") in (
        None,
        "released",
    )


def test_park_keeps_exit_coordinates(
    sup: Supervisor, monkeypatch: pytest.MonkeyPatch
) -> None:
    from claude_bundles import project_ask_abort

    seat = _register(sup, purpose="operator-proxy")
    rid = seat.registration_id
    reg.bind_session_address(rid, chat_url="https://claude.ai/cowork/cse_pw_w2g")
    row = _row(rid)
    pid, ticks = row["chrome_pid"], row["root_starttime_ticks"]

    project_ask_abort.deregister_on_exit(seat, purpose="operator-proxy")

    assert sup.wait_exit(pid)
    parked = _row(rid)
    assert parked["status"] == "dormant"
    assert (parked["chrome_pid"], parked["root_starttime_ticks"]) == (pid, ticks)
    assert _exact_exit(parked, pid, ticks)
    decision = custody_decision(parked)
    assert (decision.retain, decision.reason) == (False, "verified_exit")
    assert (
        next(r for r in _journal() if r["event"] == "custody_exited")["site"] == "park"
    )
    # Still releasable: the dormant TTL reclaim takes it.
    assert reg.reclaim_dormant_rows(now=time.time() + 10, ttl_s=1.0) == [rid]

    # A stop that is not confirmed refuses the park; the exit path retains the row.
    held = _register(sup, purpose="operator-proxy")
    held_rid = held.registration_id
    reg.bind_session_address(held_rid, chat_url="https://claude.ai/cowork/cse_pw_w2g2")
    held_pid = _row(held_rid)["chrome_pid"]
    with monkeypatch.context() as scoped:
        scoped.setattr(cdp_lane, "SIGNAL_CHILD", _refuse_signal)
        project_ask_abort.deregister_on_exit(held, purpose="operator-proxy")
    refusals = [
        r
        for r in _journal()
        if r["event"] == "dormant_refused" and r.get("registration_id") == held_rid
    ]
    assert [r["reason"] for r in refusals] == ["custody_retained"]
    retained = _row(held_rid)
    assert retained["status"] == "retained" and retained["chrome_pid"] == held_pid
    assert retained["custody"]["custody_state"] == "owned" and sup.alive(held_pid)

    # D5: the dead-Chrome park keeps coordinates on custody rows, nulls on legacy.
    exited_row = {**parked, "status": "active"}
    assert hygiene._park_dead_chrome_row(rid, exited_row, now=1.0)["chrome_pid"] == pid
    legacy = {k: v for k, v in exited_row.items() if k != "custody"}
    assert hygiene._park_dead_chrome_row(rid, legacy, now=1.0)["chrome_pid"] is None


def _wait_exec_in_place(pid: int, marker: str) -> None:
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        cmdline = Path(f"/proc/{pid}/cmdline").read_bytes().decode()
        if marker not in cmdline and "time.sleep(600)" in cmdline:
            return
        time.sleep(0.02)
    raise AssertionError(f"pid {pid} never exec'd in place: {cmdline!r}")


@pytest.mark.parametrize("layout", ["real_scope", "shim", "legacy", "caller_group"])
def test_scoped_host_stop_reaches_child(
    layout: str,
    sup: Supervisor,
    killpg_spy: list[tuple[int, int]],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    stop_results: list[str] = []
    real_stop = cdp_lane.verified_stop

    def _recording_stop(row: dict, **kwargs: Any) -> str:
        stop_results.append(real_stop(row, **kwargs))
        return stop_results[-1]

    monkeypatch.setattr(cdp_lane, "verified_stop", _recording_stop)
    kwargs = {"start_new_session": True, "close_fds": True}  # _launch_chrome's

    if layout == "real_scope":
        probe = (
            subprocess.run(
                ["systemd-run", "--user", "--scope", "--quiet", "/bin/true"],
                capture_output=True,
                check=False,
            )
            if shutil.which("systemd-run")
            else None
        )
        if probe is None or probe.returncode != 0:
            pytest.skip("gap: systemd-run --user --scope unavailable on this host")

        def _launch(port: int, profile: Path) -> int:
            profile.mkdir(parents=True, exist_ok=True)
            argv = cdp_lane.scoped_launch_argv(_INERT, port)
            assert argv[0] == "systemd-run"
            child = subprocess.Popen(argv, text=True, **kwargs)
            _wait_exec_in_place(child.pid, "systemd-run")
            return sup.adopt(child)

    elif layout == "shim":
        monkeypatch.setattr(shutil, "which", lambda _name: None)

        def _launch(port: int, profile: Path) -> int:
            profile.mkdir(parents=True, exist_ok=True)
            assert cdp_lane.scoped_launch_argv(_INERT, port) == _INERT
            argv = ["/bin/sh", "-c", 'exec "$@"', "cdp-host-shim", *_INERT]
            child = subprocess.Popen(argv, text=True, **kwargs)
            _wait_exec_in_place(child.pid, "cdp-host-shim")
            return sup.adopt(child)

    else:
        sup.new_session = layout != "caller_group"
        _launch = sup.launch

    seat = reg.register_lane(
        holder="pw-test",
        purpose="ask",
        launch_chrome=_launch,
        is_listening=lambda _p: False,
        job=None if layout == "legacy" else JOB,
    )
    reg._release_driver_lock(seat.registration_id)
    rid = seat.registration_id
    if layout in ("shim", "legacy"):
        _patch_row(rid, scope_unit="cdp-host-t")  # labeled: no real scope here
    row = _row(rid)
    pid = row["chrome_pid"]

    if layout in ("real_scope", "shim"):
        cmdline = Path(f"/proc/{pid}/cmdline").read_bytes().split(b"\0")
        assert [part.decode() for part in cmdline if part] == _INERT
        assert os.getpgid(pid) == pid != os.getpgid(0)
        if layout == "real_scope":
            assert row["scope_unit"].startswith(f"cdp-host-{row['port']}-")
            cgroup = Path(f"/proc/{pid}/cgroup").read_text().strip()
            with capsys.disabled():
                print(
                    f"\nW2h(a) receipt: pid={pid} pgid={os.getpgid(pid)} "
                    f"caller_pgid={os.getpgid(0)} scope_unit={row['scope_unit']} "
                    f"cgroup={cgroup!r}"
                )
        reg.detach(rid, reason="pw_test")
        assert sup.wait_exit(pid)
        assert "custody_exited" in _kinds(rid) and rid not in store.load_active()
        assert stop_results == ["stopped"]
    elif layout == "legacy":
        assert "custody" not in row and isinstance(row["root_starttime_ticks"], int)
        reg.deregister_lane(rid, kill=True, is_listening=lambda _p: True)
        assert sup.wait_exit(pid)  # S-1: a scoped legacy row is now really stopped
        assert _row(rid)["status"] == "released"
        assert "custody_exited" not in _kinds(rid)
        assert stop_results == ["stopped"]
    else:
        assert os.getpgid(pid) == os.getpgid(0)
        killpg_spy.clear()
        with pytest.raises(RegistrationPaused) as info:
            reg.detach(rid, reason="pw_test")
        assert info.value.data["reason"] == "custody_owned"
        assert killpg_spy == [] and sup.alive(pid)  # never the caller's own group
        assert stop_results == ["refused"]
    assert "signals_only" not in stop_results


def test_refused_cleanup_signals_nothing(
    sup: Supervisor,
    killpg_spy: list[tuple[int, int]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from universal_protocol.errors import ProtocolError

    def _tab_row(host: dict[str, Any], tab_id: str) -> dict[str, Any]:
        return {
            "registration_id": tab_id,
            "status": "tab",
            "port": host["port"],
            "host_registration_id": host["registration_id"],
            "target_id": "T-1",
            "holder": "pw-tab",
            "profile_suffix": host["profile_suffix"],
            "profile": host["profile"],
            "started_at": time.time(),
        }

    def _fresh(**fields: Any) -> tuple[str, int]:
        seat = _register(sup)
        if fields:
            _patch_row(seat.registration_id, **fields)  # labeled setup
        return seat.registration_id, _row(seat.registration_id)["chrome_pid"]

    refused: list[tuple[str, int]] = []
    killpg_spy.clear()

    rid, pid = _fresh(seat_lane="lane-x", seat_bound_at=time.time())
    with pytest.raises(ProtocolError) as info:
        reg.detach(rid, reason="pw_test")
    assert info.value.code == "seat.open_on_detach"
    refused.append((rid, pid))

    rid, pid = _fresh(superseded_by="successor")
    with pytest.raises(ProtocolError) as info:
        reg.detach(rid, reason="pw_test")
    assert info.value.code == "standdown.missing"
    refused.append((rid, pid))

    rid, pid = _fresh()
    _seed_row("tab-detach", _tab_row(_row(rid), "tab-detach"))
    before = store.ACTIVE_JSON.read_bytes()
    with pytest.raises(RegistrationPaused) as info:
        reg.detach(rid, reason="pw_test")
    assert info.value.data["reason"] == "custody_owned"
    assert store.ACTIVE_JSON.read_bytes() == before
    refused.append((rid, pid))

    # Tab sharers and no listener: the refusal still comes before any stop.
    rid, pid = _fresh()
    _seed_row("tab-dereg", _tab_row(_row(rid), "tab-dereg"))
    reg.deregister_lane(rid, kill=True, is_listening=lambda _p: False)
    row = _row(rid)
    assert (row["status"], row["retain_reason"]) == ("retained", "tab_sharers")
    assert "deregister_kill_refused_tab_sharers" in _kinds(rid)
    refused.append((rid, pid))

    rid, pid = _fresh(status="released", seat_lane="lane-y", seat_bound_at=time.time())
    before = store.ACTIVE_JSON.read_bytes()
    reg.deregister_lane(rid, kill=True)
    assert "deregister_kill_refused_seat_open" in _kinds(rid)
    assert store.ACTIVE_JSON.read_bytes() == before
    refused.append((rid, pid))

    rid, pid = _fresh(chat_url="https://claude.ai/cowork/cse_pw_w2i")
    _seed_row("tab-park", _tab_row(_row(rid), "tab-park"))
    before = store.ACTIVE_JSON.read_bytes()
    assert reg.make_dormant(rid) is None
    assert store.ACTIVE_JSON.read_bytes() == before
    assert any(
        r["event"] == "dormant_refused" and r["reason"] == "tab_sharers"
        for r in _journal()
        if r.get("registration_id") == rid
    )
    refused.append((rid, pid))

    for rid, pid in refused:
        assert sup.alive(pid), rid
        assert "custody_exited" not in _kinds(rid), rid
        assert _row(rid)["custody"]["custody_state"] == "owned", rid
    assert killpg_spy == []

    # Prune: a refused stop on the first row pauses it and the loop continues.
    lane = "lane-prune"
    first, first_pid = _fresh(parent_thread=lane, seat_closed_at=time.time())
    second, second_pid = _fresh(parent_thread=lane, seat_closed_at=time.time())

    async def _sealed(_rid: str) -> None:
        return None

    monkeypatch.setattr(
        "cdp_ask.cse_session_harvest.seal_predecessor_cse_to_tape", _sealed
    )
    # Labeled stand-in: the eviction census misses these live children.
    monkeypatch.setattr(lifecycle, "_chrome_child_live", lambda _row, _listen: False)

    def _refuse_first(target: int) -> None:
        if target == first_pid:
            raise PermissionError("refused")
        cdp_lane._default_signal_child(target)

    monkeypatch.setattr(cdp_lane, "SIGNAL_CHILD", _refuse_first)
    detached = reg.prune_superseded_lane_hosts(lane)
    assert detached == [second]
    assert sup.alive(first_pid) and sup.wait_exit(second_pid)
    assert _row(first)["custody"]["custody_state"] == "owned"
    assert second not in store.load_active()
    assert all(pgid != first_pid for pgid, _sig in killpg_spy)


def _dormant_operator_seat(sup: Supervisor, lane: str, url: str) -> tuple[str, int]:
    seat = _register(sup, job=None, purpose="operator-proxy", parent_thread=lane)
    rid = seat.registration_id
    reg.bind_session_address(rid, chat_url=url)
    old_pid = _row(rid)["chrome_pid"]
    assert reg.make_dormant(rid, is_listening=lambda _p: False) is not None
    sup.kill(old_pid)
    return rid, old_pid


@pytest.mark.parametrize("leg", ["default_signaller", "signal_refused", "except_path"])
def test_relaunch_unwind_settles_new_child(
    leg: str, sup: Supervisor, monkeypatch: pytest.MonkeyPatch
) -> None:
    rid, old_pid = _dormant_operator_seat(
        sup, f"lane-{leg}", f"https://claude.ai/cowork/cse_pw_w2j_{leg}"
    )

    def _close_seat() -> None:
        # Labeled setup: another process closes the seat after activation.
        _patch_row(rid, seat_closed_at=time.time(), seat_close_reason="superseded")

    if leg == "except_path":
        real_activate = dormant.activate_allocating_row

        def _activate_then_fail(*args: Any, **kwargs: Any) -> dict[str, Any]:
            real_activate(*args, **kwargs)
            _close_seat()
            raise RuntimeError("injected after activation")

        monkeypatch.setattr(dormant, "activate_allocating_row", _activate_then_fail)
        expected: type[Exception] = RuntimeError
    else:
        real_place = dormant._place_display

        def _place_then_close(registration_id: str, display: str) -> None:
            real_place(registration_id, display)
            _close_seat()

        monkeypatch.setattr(dormant, "_place_display", _place_then_close)
        expected = RegistryError
    if leg == "signal_refused":
        monkeypatch.setattr(cdp_lane, "SIGNAL_CHILD", _refuse_signal)

    with pytest.raises(expected):
        reg.relaunch_dormant(
            rid, launch_chrome=sup.launch, is_listening=lambda _p: False, job=JOB
        )

    row = _row(rid)
    new_pid = row["chrome_pid"]
    assert new_pid in sup.children and new_pid != old_pid
    assert row["seat_closed_at"] is not None
    assert not reg.is_driver_lock_held(rid)
    if leg == "signal_refused":
        assert row["status"] == "active" and sup.alive(new_pid)
        assert row["custody"]["custody_state"] == "owned"
        assert "custody_exited" not in _kinds(rid)
    else:
        assert sup.wait_exit(new_pid)  # the relaunched child, not the old one
        assert row["status"] == "dormant"
        assert _exact_exit(row, new_pid, row["root_starttime_ticks"])
        exited = next(r for r in _journal() if r["event"] == "custody_exited")
        assert exited["site"] == "relaunch_unwind" and exited["chrome_pid"] == new_pid


def test_reaper_paths_skip_retained_custody(
    sup: Supervisor,
    killpg_spy: list[tuple[int, int]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    url = "https://claude.ai/cowork/cse_pw_w2k"
    owned = _register(sup)
    legacy_ttl = _register(sup, job=None)
    legacy_dead = _register(sup, job=None)
    reg.bind_session_address(owned.registration_id, chat_url=url)
    for seat in (owned, legacy_ttl, legacy_dead):
        reg.deregister_lane(seat.registration_id, reason="probe_failed")
    # Labeled setup: age both TTL candidates past the orphan TTL.
    for seat in (owned, legacy_ttl):
        _patch_row(seat.registration_id, orphaned_at=time.time() - 10 * 86400)
    # A second row may not hold the same URL through the public bind.
    _patch_row(legacy_dead.registration_id, chat_url=url)
    owned_pid = _row(owned.registration_id)["chrome_pid"]
    ttl_pid = _row(legacy_ttl.registration_id)["chrome_pid"]
    sup.kill(_row(legacy_dead.registration_id)["chrome_pid"])
    listening = {
        _row(owned.registration_id)["port"],
        _row(legacy_ttl.registration_id)["port"],
    }

    # (ii) the attach-time URL reaper: owned row untouched, legacy dead row released.
    owned_before = copy.deepcopy(_row(owned.registration_id))
    with store.ports_lock():
        active = store.load_active()
        reaped = cdp_lane_reaper.release_dead_chat_url_holders(
            active,
            lambda _p: False,
            url,
            pid_alive=_real_pid_alive,
            is_attached=lambda _rid: False,
        )
        assert reaped == [legacy_dead.registration_id]
        assert active[owned.registration_id] == owned_before
        assert active[legacy_dead.registration_id]["status"] == "released"

    # The reaper's kill hook itself never signals a custody row.
    killpg_spy.clear()
    hygiene._kill_legacy_orphan_row(_row(owned.registration_id))
    assert killpg_spy == [] and sup.alive(owned_pid)

    # (i) the standing pass past TTL: owned row kept, legacy row killed and released.
    monkeypatch.setattr(
        "claude_bundles.cdp_lane_reaper.orphaned_alive_ttl_s", lambda: 3600.0
    )
    # Stand-in for the browser's page list: reachable, with no CSE page attached.
    monkeypatch.setattr("claude_bundles.cdp_orphans._fetch_json", lambda _url: [])
    reg.hygiene_reclaim_extended(is_listening=lambda port: port in listening)
    assert _row(owned.registration_id) == owned_before and sup.alive(owned_pid)
    assert sup.wait_exit(ttl_pid)
    assert all(pgid != owned_pid for pgid, _sig in killpg_spy)
    assert (ttl_pid, signal.SIGTERM) in killpg_spy
    assert store.load_active().get(legacy_ttl.registration_id, {}).get("status") in (
        None,
        "released",
        "orphaned_retry",
    )


@pytest.mark.parametrize("refuse", [False, True])
def test_rollback_settles_custody_before_pop(
    refuse: bool, sup: Supervisor, monkeypatch: pytest.MonkeyPatch
) -> None:
    real_append = store.append_log
    fired: list[str] = []

    def _fail_register_once(event: str, record: dict[str, Any]) -> None:
        # Labeled setup: the journal append after activation's write fails once.
        if event == "register" and not fired:
            fired.append(str(record["registration_id"]))
            raise OSError("injected journal failure")
        real_append(event, record)

    monkeypatch.setattr(store, "append_log", _fail_register_once)
    if refuse:
        monkeypatch.setattr(cdp_lane, "SIGNAL_CHILD", _refuse_signal)

    with pytest.raises(OSError, match="injected journal failure"):
        reg.register_lane(
            holder="pw-test",
            purpose="ask",
            launch_chrome=sup.launch,
            is_listening=lambda _p: False,
            job=JOB,
        )

    rid = fired[0]
    (pid,) = sup.children
    if refuse:
        row = _row(rid)
        assert row["status"] == "active" and row["chrome_pid"] == pid
        assert row["custody"]["custody_state"] == "owned" and sup.alive(pid)
        assert Path(row["profile"]).exists()
        assert "alloc_failed" not in _kinds(rid)
        assert not reg.is_driver_lock_held(rid)
    else:
        assert sup.wait_exit(pid)
        assert rid not in store.load_active()
        kinds = _kinds(rid)
        assert kinds.index("custody_exited") < kinds.index("alloc_failed")
        exited = next(r for r in _journal() if r["event"] == "custody_exited")
        assert exited["site"] == "rollback" and exited["chrome_pid"] == pid


def test_owner_writer_ships_with_exit_writer(sup: Supervisor) -> None:
    # Leg 1: a registered browser is released by detach only after a verified exit.
    seat = _register(sup)
    rid = seat.registration_id
    row = _row(rid)
    pid, ticks = row["chrome_pid"], row["root_starttime_ticks"]
    reg.detach(rid, reason="pw_test")
    assert sup.wait_exit(pid) and rid not in store.load_active()
    detached = next(r for r in _journal() if r["event"] == "detached")
    assert _exact_exit(detached, pid, ticks)

    # Leg 2: a browser that dies on its own is released by one hygiene pass.
    lost = _register(sup)
    lost_rid = lost.registration_id
    sup.kill(_row(lost_rid)["chrome_pid"])
    reg.hygiene_reclaim_extended()
    assert store.load_active().get(lost_rid, {}).get("status") in (None, "released")
    assert "custody_exited" in _kinds(lost_rid)


def test_legacy_rows_keep_existing_cleanup(
    sup: Supervisor,
    settle_spy: list[dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def _no_probe(*_a: Any, **_k: Any) -> str:
        raise AssertionError("a legacy row must never be probed by W2")

    monkeypatch.setattr(custody_write, "exact_child_state", _no_probe)
    stops: list[str] = []
    monkeypatch.setattr(
        cdp_lane,
        "verified_stop",
        lambda row, **_k: stops.append(row["registration_id"]),
    )

    def _legacy(**kwargs: Any) -> str:
        seat = _register(sup, job=None, **kwargs)
        assert not str(_row(seat.registration_id).get("scope_unit") or "").startswith(
            "cdp-host-"
        )
        return seat.registration_id

    # V2 then V1: listen-gated stop, ``released``, no second stop without a listener.
    rid = _legacy()
    reg.deregister_lane(rid, kill=True, is_listening=lambda _p: True)
    assert _row(rid)["status"] == "released" and stops == [rid]
    reg.deregister_lane(rid, kill=True, is_listening=lambda _p: False)
    assert stops == [rid] and _kinds(rid) == ["allocating", "register", "deregister"]
    quiet = _legacy()
    reg.deregister_lane(quiet, kill=True, is_listening=lambda _p: False)
    assert _row(quiet)["status"] == "released" and stops == [rid]

    # V3: detach pops; with no listener it stops nothing.
    rid = _legacy()
    result = reg.detach(rid, reason="pw_test")
    assert rid not in store.load_active() and result["listener_killed"] is False
    assert _kinds(rid)[-1] == "detached"

    # V4: park nulls ``chrome_pid``; D1: a failed relaunch restores the dormant row.
    rid = _legacy(purpose="operator-proxy")
    reg.bind_session_address(rid, chat_url="https://claude.ai/cowork/cse_pw_h")
    assert reg.make_dormant(rid, is_listening=lambda _p: True) is not None
    parked = _row(rid)
    assert parked["status"] == "dormant" and parked["chrome_pid"] is None
    assert stops[-1] == rid

    def _boom(_port: int, _profile: Path) -> int:
        raise RuntimeError("launch failed")

    with pytest.raises(RuntimeError):
        reg.relaunch_dormant(rid, launch_chrome=_boom, job=None)
    assert _row(rid) == parked
    assert _kinds(rid)[-1] == "dormant_relaunch_failed"

    # D2: a failed mint is popped. Hygiene dead branch: released with a null pid.
    with pytest.raises(RuntimeError):
        reg.register_lane(
            holder="pw-test", purpose="ask", launch_chrome=_boom, job=None
        )
    assert "alloc_failed" in [r["event"] for r in _journal()]
    dead = _legacy()
    sup.kill(_row(dead)["chrome_pid"])
    stops_before = list(stops)
    reg.hygiene_reclaim_extended()
    reap = next(r for r in _journal() if r["event"] == "dead_chrome_reap")
    assert reap["registration_id"] == dead and reap["chrome_pid"] is None
    assert stops == stops_before

    assert settle_spy and {call["outcome"] for call in settle_spy} == {"not_custody"}
    assert "custody_exited" not in [r["event"] for r in _journal()]
