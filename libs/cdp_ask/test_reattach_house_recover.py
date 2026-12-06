"""P-R reattach-house (W3b): R6 selectors R7-R11 and R13, plus the client body.

Every case posts to the real route on a private registry. Seeded rows
("labeled setup") name a child through a fake ``/proc``
(``cdp_lane.PROC_ROOT``, field 22 = start ticks). Chrome is never launched:
``cdp_lane._launch_chrome`` is a stub, so a mint a broken route makes by
mistake is counted, not started.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest
from claude_bundles import cdp_registry as reg
from claude_bundles.cdp_registry.custody import custody_decision
from fastapi.testclient import TestClient

pytestmark = pytest.mark.offline

_URL = "/v1/project-ask/reattach-house"
_LAUNCH_PID = 4242
_LAUNCH_TICKS = 424200


@dataclass
class House:
    """The route under test plus the spies on what it may call."""

    client: TestClient
    proc: Path
    mints: list[dict[str, Any]] = field(default_factory=list)
    reattaches: list[tuple[str, dict[str, Any]]] = field(default_factory=list)

    def set_proc(self, pid: int, ticks: int) -> None:
        stat_dir = self.proc / str(pid)
        stat_dir.mkdir(parents=True, exist_ok=True)
        zeros = " ".join(["0"] * 18)
        (stat_dir / "stat").write_text(f"{pid} (chrome) S {zeros} {ticks} 0\n")


def _noop_launch(port: int, profile: Path) -> int:
    profile.mkdir(parents=True, exist_ok=True)
    return _LAUNCH_PID


@pytest.fixture
def house(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> House:
    """Private registry (the ``isolated_registry`` pattern), fake /proc, spies."""
    root = tmp_path / "cdp-registry"
    root.mkdir()
    regs = root / "registrations"
    regs.mkdir()
    for name, value in {
        "REGISTRY_DIR": root,
        "REGISTRY_LOG": root / "registry.jsonl",
        "ACTIVE_JSON": root / "active.json",
        "SESSIONS_JSON": root / "sessions.json",
        "SESSION_TRANSITIONS_JSONL": root / "session_transitions.jsonl",
        "PORTS_LOCK": root / "ports.lock",
        "REGISTRATIONS_DIR": regs,
    }.items():
        monkeypatch.setattr(reg._store, name, value)
    monkeypatch.setattr(reg, "_HELD_LOCKS", {})
    monkeypatch.setattr(reg, "PORT_RANGE", range(9223, 9228))
    monkeypatch.setattr(reg, "RECLAIM_TRASH_DIR", tmp_path / "reclaim-trash")
    monkeypatch.setenv("ULG_BROWSER_ADMISSION_PREFLIGHT", "off")
    profiles = tmp_path / "profiles"
    profiles.mkdir()
    monkeypatch.setattr(
        reg.cdp_lane,
        "profile_for",
        lambda suffix: profiles / f"claude-ai-chrome-profile-{suffix}",
    )
    monkeypatch.setattr(reg.cdp_lane, "PRIMARY_PROFILE", profiles / "primary")
    (profiles / "primary").mkdir()
    monkeypatch.setattr(reg.cdp_lane, "_launch_chrome", _noop_launch)
    monkeypatch.setattr(reg.cdp_lane, "is_listening", lambda _p: False)
    proc = tmp_path / "proc"
    proc.mkdir()
    monkeypatch.setattr(reg.cdp_lane, "PROC_ROOT", proc)

    from cdp_ask.app import create_app

    state = House(client=TestClient(create_app()), proc=proc)
    # A launched stub child has an exact identity, so a mint that carried a
    # job would be recorded as owned.
    state.set_proc(_LAUNCH_PID, _LAUNCH_TICKS)
    real_register, real_reattach = reg.register_lane, reg.reattach

    def _register_spy(*args: Any, **kwargs: Any) -> Any:
        state.mints.append(kwargs)
        return real_register(*args, **kwargs)

    def _reattach_spy(registration_id: str, **kwargs: Any) -> Any:
        state.reattaches.append((registration_id, kwargs))
        return real_reattach(registration_id, **kwargs)

    monkeypatch.setattr(reg, "register_lane", _register_spy)
    monkeypatch.setattr(reg, "reattach", _reattach_spy)
    return state


def _custody(rid: str, *, binding: str = "ob-1") -> dict[str, Any]:
    """Labeled setup: an owned schema-1 custody record with null proof fields."""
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
    }


def _seed_owned(
    rid: str,
    *,
    pid: int,
    ticks: int = 777,
    status: str = "active",
    purpose: str = "ask",
    port: int = 9300,
    custody: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Labeled setup: write a custody row (owned by default) under the real lock."""
    row = {
        "registration_id": rid,
        "port": port,
        "profile_suffix": f"reg-{rid}",
        "profile": f"/tmp/claude-ai-chrome-profile-reg-{rid}",
        "holder": "project-ask-111",
        "holder_pid": 111,
        "purpose": purpose,
        "status": status,
        "chrome_pid": pid,
        "root_starttime_ticks": ticks,
        "started_at": 1.0,
        "custody": custody if custody is not None else _custody(rid),
    }
    with reg._store.ports_lock():
        active = reg._store.load_active()
        active[rid] = row
        reg._store.write_active(active)
    return row


def _dormant_legacy(purpose: str = "ask") -> str:
    """Setup through the real path: an uncustodied dormant submit-holder seat."""
    seat = reg.register_lane(
        holder="cdp-model-endpoint",
        purpose=purpose,
        launch_chrome=_noop_launch,
        is_listening=lambda _p: False,
        job=None,
    )
    reg.bind_session_address(
        seat.registration_id, chat_url="https://claude.ai/cowork/cse_pr_recover"
    )
    reg._release_driver_lock(seat.registration_id)
    assert reg.make_dormant(seat.registration_id, is_listening=lambda _p: False)
    row = reg._store.load_active()[seat.registration_id]
    assert row["status"] == "dormant" and row.get("custody") is None
    return seat.registration_id


def _state() -> tuple[bytes, int]:
    """The "unchanged" witness: ``active.json`` bytes and the journal length."""
    active, log = reg._store.ACTIVE_JSON, reg._store.REGISTRY_LOG
    lines = len(log.read_text().splitlines()) if log.exists() else 0
    return (active.read_bytes() if active.exists() else b""), lines


def _row(rid: str) -> dict[str, Any]:
    return reg._store.load_active()[rid]


def test_modules_under_test_come_from_this_tree(house: House, tmp_path: Path) -> None:
    from claude_bundles.cdp_registry import lifecycle

    import cdp_ask.app

    tree = Path(__file__).resolve().parents[2]
    for module in (cdp_ask.app, lifecycle, reg._store):
        assert Path(module.__file__).resolve().is_relative_to(tree), module.__file__
    assert reg._store.ACTIVE_JSON.is_relative_to(tmp_path)


def test_reattach_house_explicit_id_returns_original(house: House) -> None:
    dormant_id = _dormant_legacy()
    house.set_proc(4301, 777)
    _seed_owned("R", pid=4301)
    dormant_before = _row(dormant_id)
    mints = len(house.mints)

    resp = house.client.post(
        _URL,
        json={"purpose": "ask", "registration_id": "R", "owner_binding_id": "ob-1"},
    )
    try:
        body = resp.json()
        assert resp.status_code == 200, body
        assert body == {
            "ok": True,
            "registration_id": "R",
            "cdp_url": "http://127.0.0.1:9300",
            "reattached": True,
        }
        assert _row(dormant_id) == dormant_before
        assert len(house.mints) == mints
        assert [rid for rid, _kw in house.reattaches] == ["R"]
        assert house.reattaches[0][1]["job"] is None
    finally:
        reg._release_driver_lock("R")


def test_reattach_house_pause_is_not_mangled(house: House) -> None:
    dormant_id = _dormant_legacy()
    house.set_proc(4302, 777)
    _seed_owned("R", pid=4302)
    before, mints = _state(), len(house.mints)

    resp = house.client.post(
        _URL,
        json={"purpose": "ask", "registration_id": "R", "owner_binding_id": "ob-2"},
    )

    assert resp.status_code == 409, resp.text
    assert resp.json() == {
        "code": "registration_paused",
        "message": "registration paused",
        "source": "rpc",
        "retryable": False,
        "data": {"registration_id": "R", "reason": "custody_owned"},
    }
    assert "detail" not in resp.json() and "ob-2" not in resp.text
    assert len(house.mints) == mints and _state() == before
    assert _row(dormant_id)["status"] == "dormant"


def test_reattach_house_idless_protected_live_targets_pause_without_mint(
    house: House,
) -> None:
    # A protected live row of another purpose, with the lowest ID, is not a target.
    house.set_proc(4303, 777)
    _seed_owned("A-other-purpose", pid=4303, purpose="fable", port=9301)
    house.set_proc(4304, 777)
    _seed_owned("R_b", pid=4304, port=9302)

    def _assert_pauses_on(rid: str) -> None:
        before = _state()
        resp = house.client.post(_URL, json={"purpose": "ask"})
        assert resp.status_code == 409, f"{resp.status_code} {resp.text}"
        assert resp.json() == {
            "code": "registration_paused",
            "message": "registration paused",
            "source": "rpc",
            "retryable": False,
            "data": {"registration_id": rid, "reason": "custody_owned"},
        }
        assert house.mints == [] and house.reattaches == []
        assert _state() == before

    _assert_pauses_on("R_b")  # (i) exactly one target
    house.set_proc(4305, 777)
    _seed_owned("R_a", pid=4305, port=9303)
    _assert_pauses_on("R_a")  # (ii) two targets: the lowest ID is reported


def test_reattach_house_idless_skips_protected_dormant(house: House) -> None:
    # Labeled setup: an owned dormant row whose child cannot be read, so it is
    # not a live target. (A child that is plainly dead would have its exit
    # recorded on the row by the hygiene pass that every mint runs.)
    stat_dir = house.proc / "4306"
    stat_dir.mkdir()
    (stat_dir / "stat").write_text("not a stat line\n")
    protected = _seed_owned("P", pid=4306, status="dormant")
    assert custody_decision(protected).reason == "custody_owned"

    resp = house.client.post(_URL, json={"purpose": "ask"})

    body = resp.json()
    assert resp.status_code == 200, body
    assert body["ok"] is True and body["reattached"] is False
    assert body["registration_id"] != "P"
    reg._release_driver_lock(body["registration_id"])
    assert _row("P") == protected
    assert house.reattaches == []
    assert len(house.mints) == 1 and house.mints[0]["job"] is None
    minted = _row(body["registration_id"])
    # The stub child has an exact identity, so only the missing job keeps the
    # minted row uncustodied.
    assert minted["chrome_pid"] == _LAUNCH_PID
    assert minted["root_starttime_ticks"] == _LAUNCH_TICKS
    assert "custody" not in minted and "custody_job" not in minted
    assert custody_decision(minted).reason == "unprotected"


def test_reattach_house_idless_skips_dormant_with_verified_exit(house: House) -> None:
    # Labeled setup: a dormant row its owner parked after a verified exit.
    exited = {
        **_custody("X"),
        "custody_state": "exited",
        "verified_exit": {
            "cleanup_op_id": "c-1",
            "chrome_pid": 4308,
            "root_starttime_ticks": 777,
        },
    }
    parked = _seed_owned("X", pid=4308, status="dormant", custody=exited)
    decision = custody_decision(parked)
    assert (decision.retain, decision.reason) == (False, "verified_exit")

    # By ID the row is refused, not woken: its browser is recorded as gone.
    by_id = house.client.post(_URL, json={"purpose": "ask", "registration_id": "X"})
    assert (by_id.status_code, by_id.json().get("code")) == (409, "reattach_refused")
    assert "registration exited" in by_id.json()["message"]
    assert house.mints == []
    house.reattaches.clear()

    # Without an ID the row is passed over and a new seat is minted.
    resp = house.client.post(_URL, json={"purpose": "ask"})
    body = resp.json()
    assert resp.status_code == 200, body
    assert body["reattached"] is False and body["registration_id"] != "X"
    reg._release_driver_lock(body["registration_id"])
    assert house.reattaches == [] and len(house.mints) == 1
    assert _row("X")["status"] == "dormant" and _row("X")["custody"] == exited


def test_reattach_house_idless_dead_child_does_not_block_mint(house: House) -> None:
    house.set_proc(4307, 778)  # the pid runs with other start ticks
    stale = _seed_owned("R", pid=4307, ticks=777)
    assert custody_decision(stale).retain

    resp = house.client.post(_URL, json={"purpose": "ask"})

    body = resp.json()
    assert resp.status_code == 200, body
    assert body["reattached"] is False and body["registration_id"] != "R"
    reg._release_driver_lock(body["registration_id"])
    assert len(house.mints) == 1 and house.reattaches == []


def test_reattach_house_non_object_body_is_422_not_mint(house: House) -> None:
    before = _state()
    headers = {"content-type": "application/json"}
    for raw in ("[]", '"ask"', "7", "null", ""):
        resp = house.client.post(_URL, content=raw, headers=headers)
        assert resp.status_code == 422, f"body {raw!r}: {resp.status_code} {resp.text}"
        assert house.mints == [] and house.reattaches == [], f"body {raw!r}"
        assert _state() == before, f"body {raw!r}"

    control = house.client.post(_URL, json={})
    body = control.json()
    assert control.status_code == 200, body
    assert body["ok"] is True and body["reattached"] is False
    reg._release_driver_lock(body["registration_id"])
    assert len(house.mints) == 1
    assert house.mints[0]["purpose"] == "ask" and house.mints[0]["job"] is None


def test_client_sends_recovery_fields_only_when_set(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from cdp_ask.client import CdpAskClient

    sent: list[tuple[str, str, dict[str, Any] | None]] = []

    def _record(self: Any, method: str, path: str, *, json_body=None, client=None):
        sent.append((method, path, json_body))
        return {"ok": True}

    monkeypatch.setattr(CdpAskClient, "_request", _record)
    relay = CdpAskClient(base_url="http://cdp-ask.invalid")
    relay.reattach_house(purpose="ask")
    relay.reattach_house(purpose="ask", registration_id="R", owner_binding_id="ob-1")

    assert sent == [
        ("POST", _URL, {"purpose": "ask"}),
        (
            "POST",
            _URL,
            {"purpose": "ask", "registration_id": "R", "owner_binding_id": "ob-1"},
        ),
    ]
