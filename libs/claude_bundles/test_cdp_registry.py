"""Unit tests for CDP port registry — alloc/dealloc/contention without Chrome."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
from pathlib import Path
from typing import Any

import pytest

from claude_bundles import cdp_orphans
from claude_bundles import cdp_registry as reg
from claude_bundles.conftest import FAKE_CHROME_PID
from claude_bundles.x_display_capacity import _load_pin_lanes as _load_pin_lanes_real

pytestmark = pytest.mark.offline


@pytest.fixture
def isolated_registry(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    root = tmp_path / "cdp-registry"
    root.mkdir()
    regs = root / "registrations"
    regs.mkdir()
    monkeypatch.setattr(reg._store, "REGISTRY_DIR", root)
    monkeypatch.setattr(reg._store, "REGISTRY_LOG", root / "registry.jsonl")
    monkeypatch.setattr(reg._store, "ACTIVE_JSON", root / "active.json")
    monkeypatch.setattr(reg._store, "PORTS_LOCK", root / "ports.lock")
    monkeypatch.setattr(reg._store, "REGISTRATIONS_DIR", regs)
    monkeypatch.setattr(reg, "REGISTRY_DIR", root)
    monkeypatch.setattr(reg, "REGISTRY_LOG", root / "registry.jsonl")
    monkeypatch.setattr(reg, "ACTIVE_JSON", root / "active.json")
    monkeypatch.setattr(reg, "PORTS_LOCK", root / "ports.lock")
    monkeypatch.setattr(reg, "REGISTRATIONS_DIR", regs)
    monkeypatch.setattr(reg, "_HELD_LOCKS", {})
    monkeypatch.setattr(reg, "PORT_RANGE", range(9223, 9226))  # tiny pool
    # Avoid real profile paths under ~/.gateway
    profiles = tmp_path / "profiles"
    profiles.mkdir()
    monkeypatch.setattr(
        reg.cdp_lane,
        "profile_for",
        lambda suffix: profiles / f"claude-ai-chrome-profile-{suffix}",
    )
    return root


def _noop_launch(port: int, profile: Path) -> int:
    profile.mkdir(parents=True, exist_ok=True)
    return FAKE_CHROME_PID


def _owned_launch(port: int, profile: Path) -> int:
    """Chrome pid this test spawned: its own session, so the stop guard allows it."""
    profile.mkdir(parents=True, exist_ok=True)
    proc = subprocess.Popen(
        ["sleep", "30"],
        start_new_session=True,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    return proc.pid


def _write_accounts_yaml(tmp_path: Path, extra: dict[str, Any] | None = None) -> Path:
    import yaml

    from claude_bundles.cdp_registry.models import ACCOUNTS_CONFIG_PATH

    raw = yaml.safe_load(ACCOUNTS_CONFIG_PATH.read_text(encoding="utf-8"))
    if extra:
        raw.update(extra)
    path = tmp_path / "accounts.yaml"
    path.write_text(yaml.dump(raw, default_flow_style=False), encoding="utf-8")
    return path


def test_validate_default_display_missing_accounts_config(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from claude_bundles.cdp_registry.models import (
        AccountDisplayError,
        validate_default_display_resolved,
    )

    missing = tmp_path / "no-such-accounts.yaml"
    monkeypatch.setenv("CDP_ACCOUNTS_CONFIG_PATH", str(missing))
    with pytest.raises(AccountDisplayError, match="missing accounts config"):
        validate_default_display_resolved(":2")


def test_validate_default_display_malformed_accounts_config(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from claude_bundles.cdp_registry.models import (
        AccountDisplayError,
        validate_default_display_resolved,
    )

    bad = tmp_path / "bad-accounts.yaml"
    bad.write_text("never:\n  - :1\n displays: not-a-map\n", encoding="utf-8")
    monkeypatch.setenv("CDP_ACCOUNTS_CONFIG_PATH", str(bad))
    with pytest.raises(AccountDisplayError, match="malformed accounts config"):
        validate_default_display_resolved(":2")


@pytest.mark.parametrize("forbidden_display", [":1", ":3", ":8"])
def test_cdp_account_displays_rejects_forbidden_display_map(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    forbidden_display: str,
) -> None:
    from claude_bundles.cdp_registry.models import AccountDisplayError, account_display

    path = _write_accounts_yaml(
        tmp_path,
        {
            "cdp_account_displays": {
                "account-2": forbidden_display,
            }
        },
    )
    monkeypatch.setenv("CDP_ACCOUNTS_CONFIG_PATH", str(path))
    with pytest.raises(AccountDisplayError, match="may not map"):
        account_display("account-2")


def test_cdp_account_displays_rejects_duplicate_display_claim(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from claude_bundles.cdp_registry.models import AccountDisplayError, account_display

    path = _write_accounts_yaml(
        tmp_path,
        {
            "cdp_account_displays": {
                "account-2": ":4",
                "account-3": ":4",
            }
        },
    )
    monkeypatch.setenv("CDP_ACCOUNTS_CONFIG_PATH", str(path))
    with pytest.raises(AccountDisplayError, match="duplicate display claim"):
        account_display("account-2")


def test_accounts_yaml_structure_committed_defaults(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from claude_bundles.cdp_registry.models import ACCOUNTS_CONFIG_PATH, display_rows

    monkeypatch.setenv("CDP_ACCOUNTS_CONFIG_PATH", str(ACCOUNTS_CONFIG_PATH))
    rows = display_rows()
    for disp, meta in rows.items():
        assert meta.get("owner")
        assert meta.get("kind") in {
            "cdp_default",
            "messages",
            "cdp_account",
            "cursor",
        }
    assert rows[":2"]["kind"] == "cdp_default"
    assert rows[":3"]["kind"] == "messages"
    assert rows[":4"]["kind"] == "cdp_account"
    assert rows[":8"]["kind"] == "cursor"

    import yaml

    raw = yaml.safe_load(ACCOUNTS_CONFIG_PATH.read_text(encoding="utf-8"))
    assert raw.get("never") == [":1"]
    extra = tmp_path / "bad-map.yaml"
    bad = dict(raw)
    bad["cdp_account_displays"] = {"account-2": ":2"}
    extra.write_text(yaml.dump(bad), encoding="utf-8")
    monkeypatch.setenv("CDP_ACCOUNTS_CONFIG_PATH", str(extra))
    from claude_bundles.cdp_registry.models import AccountDisplayError, account_display

    with pytest.raises(AccountDisplayError):
        account_display("account-2")


def test_register_lane_records_display(
    isolated_registry: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("CDP_DISPLAY", ":7")
    r = reg.register_lane(
        holder="display-test",
        launch_chrome=_noop_launch,
        is_listening=lambda _p: False,
        job=None,
    )
    assert r.display == ":7"
    active = reg._load_active()
    assert active[r.registration_id]["display"] == ":7"


def test_register_lane_records_mission_lineage(isolated_registry: Path) -> None:
    r = reg.register_lane(
        holder="hop-test",
        purpose="operator-proxy",
        mission_kind="hop",
        parent_thread="6655",
        launch_chrome=_noop_launch,
        is_listening=lambda _p: False,
        job=None,
    )
    assert r.mission_kind == "hop"
    assert r.parent_thread == "6655"
    row = reg._load_active()[r.registration_id]
    assert row["mission_kind"] == "hop"
    assert row["parent_thread"] == "6655"


def test_register_lane_rejects_unknown_mission_kind(isolated_registry: Path) -> None:
    with pytest.raises(reg.RegistryError, match="mission_kind"):
        reg.register_lane(
            holder="bad-kind",
            mission_kind="nested",
            launch_chrome=_noop_launch,
            is_listening=lambda _p: False,
            job=None,
        )


def test_deregister_kill_true_on_orphaned_alive(
    isolated_registry: Path, cdp_lane_signal_recorder: list[tuple[str, int, int]]
) -> None:
    import signal

    r = reg.register_lane(
        holder="a",
        launch_chrome=_owned_launch,
        is_listening=lambda _p: False,
        job=None,
    )
    chrome_pid = reg._load_active()[r.registration_id]["chrome_pid"]
    reg.deregister_lane(
        r.registration_id,
        reason="probe_failed",
        is_listening=lambda _p: True,
    )
    assert reg._load_active()[r.registration_id]["status"] == "orphaned_alive"
    assert cdp_lane_signal_recorder == []
    reg.deregister_lane(
        r.registration_id,
        kill=True,
        is_listening=lambda _p: True,
    )
    assert cdp_lane_signal_recorder == [
        ("killpg", chrome_pid, signal.SIGTERM),
        ("killpg", chrome_pid, signal.SIGKILL),
    ]
    assert reg._load_active()[r.registration_id]["status"] == "released"


def test_concurrent_register_distinct_ports(isolated_registry: Path) -> None:
    start = threading.Barrier(2)
    hold = threading.Barrier(2)
    results: list[tuple[int, str]] = []
    errors: list[BaseException] = []

    def worker(holder: str) -> None:
        try:
            start.wait(timeout=5)
            r = reg.register_lane(
                holder=holder,
                purpose="ask",
                launch_chrome=_noop_launch,
                is_listening=lambda _p: False,
                job=None,
            )
            results.append((r.port, r.profile_suffix))
            hold.wait(timeout=5)
            reg.deregister_lane(r.registration_id)
        except BaseException as exc:
            errors.append(exc)

    threads = [
        threading.Thread(target=worker, args=("holder-A",)),
        threading.Thread(target=worker, args=("holder-B",)),
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=10)

    assert not errors, errors
    ports = {p for p, _ in results}
    suffixes = {s for _, s in results}
    assert len(ports) == 2
    assert len(suffixes) == 2
    assert ports <= {9223, 9224, 9225}


def test_register_exhausted_fails_closed(isolated_registry: Path) -> None:
    regs = []
    for i in range(3):
        regs.append(
            reg.register_lane(
                holder=f"h{i}",
                launch_chrome=_noop_launch,
                is_listening=lambda _p: False,
                job=None,
            )
        )
    with pytest.raises(reg.RegistryExhaustedError, match="hygiene"):
        reg.register_lane(
            holder="overflow",
            launch_chrome=_noop_launch,
            is_listening=lambda _p: False,
            job=None,
        )
    # deregister marks released — reclaim-on-register recycles the port
    reg.deregister_lane(regs[0].registration_id)
    again = reg.register_lane(
        holder="after-release",
        launch_chrome=_noop_launch,
        is_listening=lambda _p: False,
        job=None,
    )
    assert again.port == regs[0].port


def test_deregister_marks_released_not_free(isolated_registry: Path) -> None:
    r = reg.register_lane(
        holder="a",
        launch_chrome=_noop_launch,
        is_listening=lambda _p: False,
        job=None,
    )
    reg.deregister_lane(r.registration_id, is_listening=lambda _p: False)
    active = reg._load_active()
    assert active[r.registration_id]["status"] == "released"
    assert r.registration_id not in {
        x.registration_id
        for x in reg.list_active()
        if reg._load_active()[x.registration_id]["status"] == "active"
    }


def test_deregister_voluntary_default_kills_listener(
    isolated_registry: Path, cdp_lane_signal_recorder: list[tuple[str, int, int]]
) -> None:
    import signal

    r = reg.register_lane(
        holder="a",
        launch_chrome=_owned_launch,
        is_listening=lambda _p: False,
        job=None,
    )
    chrome_pid = reg._load_active()[r.registration_id]["chrome_pid"]
    reg.deregister_lane(r.registration_id, is_listening=lambda _p: True)
    assert cdp_lane_signal_recorder == [
        ("killpg", chrome_pid, signal.SIGTERM),
        ("killpg", chrome_pid, signal.SIGKILL),
    ]
    assert reg._load_active()[r.registration_id]["status"] == "released"


def test_deregister_cse_not_found_never_kills(
    isolated_registry: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    killed: list[int] = []
    monkeypatch.setattr(reg, "_kill_listener", lambda port: killed.append(port))
    r = reg.register_lane(
        holder="a",
        launch_chrome=_noop_launch,
        is_listening=lambda _p: False,
        job=None,
    )
    reg.deregister_lane(
        r.registration_id,
        reason="cse_not_found",
        is_listening=lambda _p: True,
    )
    assert killed == []
    row = reg._load_active()[r.registration_id]
    assert row["status"] == "orphaned_alive"
    assert row["orphan_reason"] == "cse_not_found"
    visible = cdp_orphans.registered_lane_dicts()
    assert any(item["registration_id"] == r.registration_id for item in visible)


def test_list_capacity_excludes_orphaned_alive(isolated_registry: Path) -> None:
    r = reg.register_lane(
        holder="a",
        launch_chrome=_noop_launch,
        is_listening=lambda _p: False,
        job=None,
    )
    reg.deregister_lane(
        r.registration_id,
        reason="cse_not_found",
        is_listening=lambda _p: True,
    )
    assert [x.registration_id for x in reg.list_active()] == [r.registration_id]
    assert reg.list_capacity() == []
    assert reg.count_capacity_lanes() == 0


def test_kill_false_exit_leaves_listable_retained(
    isolated_registry: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    killed: list[int] = []
    monkeypatch.setattr(reg, "_kill_listener", lambda port: killed.append(port))
    r = reg.register_lane(
        holder="cdp-model-endpoint",
        purpose="operator-proxy",
        launch_chrome=_noop_launch,
        is_listening=lambda _p: False,
        job=None,
    )
    reg.deregister_lane(
        r.registration_id,
        kill=False,
        reason="retained",
        is_listening=lambda _p: True,
    )
    assert killed == []
    row = reg._load_active()[r.registration_id]
    assert row["status"] == "retained"
    assert row["retain_reason"] == "kill_false_exit"
    assert [x.registration_id for x in reg.list_active()] == [r.registration_id]
    assert [x.registration_id for x in reg.list_capacity()] == [r.registration_id]
    assert reg.count_capacity_lanes() == 1
    visible = cdp_orphans.registered_lane_dicts()
    assert any(
        item["registration_id"] == r.registration_id and item["status"] == "retained"
        for item in visible
    )


def test_reattach_refuses_retained_status(isolated_registry: Path) -> None:
    r = reg.register_lane(
        holder="seat-1",
        launch_chrome=_noop_launch,
        is_listening=lambda _p: False,
        job=None,
    )
    reg.deregister_lane(r.registration_id, kill=False, reason="retained")
    with pytest.raises(reg.RegistryError, match="not active"):
        reg.reattach(r.registration_id, holder="seat-1", job=None)


def test_hygiene_keeps_retained_live_not_orphaned_retry(
    isolated_registry: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    trash = tmp_path / "reclaim-trash"
    monkeypatch.setattr(reg, "RECLAIM_TRASH_DIR", trash)
    profiles = reg.cdp_lane.profile_for("x").parent
    profile = profiles / "claude-ai-chrome-profile-reg-retain01"
    profile.mkdir(parents=True)
    monkeypatch.setattr(
        reg.cdp_lane,
        "profile_for",
        lambda suffix: profiles / f"claude-ai-chrome-profile-{suffix}",
    )
    monkeypatch.setattr(reg.cdp_lane, "chrome_port_for_profile", lambda p: 9225)

    with reg._store.ports_lock():
        active = reg._store.load_active()
        active["kept"] = {
            "registration_id": "kept",
            "port": 9224,
            "profile_suffix": "reg-retain01",
            "profile": str(profile),
            "holder": "cdp-model-endpoint",
            "purpose": "operator-proxy",
            "status": "retained",
            "retain_reason": "kill_false_exit",
        }
        reg._store.write_active(active)

    result = reg.hygiene_reclaim_released()
    assert profile.exists()
    assert str(profile) not in result.removed_profiles
    assert 9224 not in result.reclaimed_ports
    active = reg._load_active()
    assert "kept" in active
    assert active["kept"]["status"] == "retained"


def test_hygiene_reclaims_dead_retained(
    isolated_registry: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    trash = tmp_path / "reclaim-trash"
    monkeypatch.setattr(reg, "RECLAIM_TRASH_DIR", trash)
    profiles = reg.cdp_lane.profile_for("x").parent
    profile = profiles / "claude-ai-chrome-profile-reg-retdead1"
    profile.mkdir(parents=True)
    monkeypatch.setattr(
        reg.cdp_lane,
        "profile_for",
        lambda suffix: profiles / f"claude-ai-chrome-profile-{suffix}",
    )
    monkeypatch.setattr(reg.cdp_lane, "chrome_port_for_profile", lambda _p: None)

    with reg._store.ports_lock():
        active = reg._store.load_active()
        active["dead-ret"] = {
            "registration_id": "dead-ret",
            "port": 9226,
            "profile_suffix": "reg-retdead1",
            "profile": str(profile),
            "holder": "a",
            "status": "retained",
            "retain_reason": "kill_false_exit",
        }
        reg._store.write_active(active)

    result = reg.hygiene_reclaim_released()
    assert 9226 in result.reclaimed_ports
    assert "dead-ret" not in reg._load_active()


def test_reattach_same_holder_ok(isolated_registry: Path) -> None:
    r = reg.register_lane(
        holder="seat-1",
        launch_chrome=_noop_launch,
        is_listening=lambda _p: False,
        job=None,
    )
    reg._release_driver_lock(r.registration_id)
    again = reg.reattach(r.registration_id, holder="seat-1", job=None)
    assert again.port == r.port
    assert again.registration_id == r.registration_id


def test_reattach_foreign_holder_fails(isolated_registry: Path) -> None:
    r = reg.register_lane(
        holder="seat-1",
        launch_chrome=_noop_launch,
        is_listening=lambda _p: False,
        job=None,
    )
    reg._release_driver_lock(r.registration_id)
    with pytest.raises(reg.RegistryError, match="holder mismatch"):
        reg.reattach(r.registration_id, holder="seat-2", job=None)


def test_second_driver_attach_fails_closed(isolated_registry: Path) -> None:
    r = reg.register_lane(
        holder="seat-1",
        launch_chrome=_noop_launch,
        is_listening=lambda _p: False,
        job=None,
    )
    # Drop local map but keep the flock fd open (peer process still holds lease).
    held_fd = reg._HELD_LOCKS.pop(r.registration_id)
    errors: list[BaseException] = []

    def peer() -> None:
        try:
            reg._claim_driver_lock(r.registration_id)
        except BaseException as exc:
            errors.append(exc)

    thread = threading.Thread(target=peer)
    thread.start()
    thread.join(timeout=5)
    assert len(errors) == 1
    assert isinstance(errors[0], reg.RegistryBusyError)
    reg._HELD_LOCKS[r.registration_id] = held_fd


def test_select_free_never_returns_a_free_pin_port(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A pin port that is not listening is still withheld. Missing pins do not withhold it."""
    monkeypatch.setattr(
        "claude_bundles.x_display_capacity._load_pin_lanes",
        lambda: {"messages": {"display": ":3", "port": 9250}},
    )
    port = reg.select_free_registry_port(
        lambda _port: False,
        exclude=set(),
        port_range=range(9250, 9253),
    )
    assert port == 9251
    assert port != 9250

    monkeypatch.setenv("ULG_REPO", "/tmp/cdp-fallover-no-such-repo")
    assert _load_pin_lanes_real() == {}
    monkeypatch.setattr(
        "cdp_ask.standing_pins._load_pins",
        lambda: (_ for _ in ()).throw(ValueError("malformed pins")),
    )
    assert _load_pin_lanes_real() == {}
    monkeypatch.setattr(
        "claude_bundles.x_display_capacity._load_pin_lanes",
        _load_pin_lanes_real,
    )
    open_port = reg.select_free_registry_port(
        lambda _port: False,
        exclude=set(),
        port_range=range(9250, 9253),
    )
    assert open_port == 9250


def test_select_free_skips_excluded_and_listening() -> None:
    port = reg.select_free_registry_port(
        lambda p: p == 9223,
        exclude={9224},
        port_range=range(9223, 9226),
    )
    assert port == 9225


def test_unheld_allocating_join_exceeded_lazy_export() -> None:
    from claude_bundles.cdp_registry import UnheldAllocatingJoinExceeded
    from claude_bundles.cdp_registry import lifecycle as lc
    from claude_bundles.cdp_registry.models import RegistryError

    assert UnheldAllocatingJoinExceeded is lc.UnheldAllocatingJoinExceeded
    assert isinstance(UnheldAllocatingJoinExceeded("join wait"), RegistryError)


def test_launch_failure_rolls_back_allocating(
    g1_guard,
    g1_registry_isolation,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """AP10 P0: one CookieSeedError; O1–O4 before any second register or hygiene."""
    from claude_bundles.cdp_cookie_seed import CookieSeedError
    from claude_bundles.cdp_registry.models import seat_open

    ctx = g1_registry_isolation
    if not ctx.install_token:
        pytest.fail("g1 guard not armed: P0 identity token empty")

    repo = ctx.tmp_path / "ulg-repo"
    pins = repo / "services" / "jupiter-cdp"
    pins.mkdir(parents=True)
    (pins / "pins.toml").write_text("lanes = []\n", encoding="utf-8")
    accounts = ctx.tmp_path / "accounts-ap7.yaml"
    accounts.write_text(
        "never:\n  - :1\n"
        "displays:\n"
        "  :2:\n"
        "    owner: fixture-ap7\n"
        "    kind: cdp_default\n"
        "cdp_account_displays: {}\n",
        encoding="utf-8",
    )
    sentinel = ctx.tmp_path / "storage-sentinel-ap7"
    sentinel.write_text("ap7\n", encoding="utf-8")
    monkeypatch.setenv("CDP_ACCOUNTS_CONFIG_PATH", str(accounts))
    monkeypatch.setenv("CDP_DISPLAY", ":2")
    monkeypatch.setenv("ULG_BROWSER_STORAGE_SENTINEL", str(sentinel))
    monkeypatch.setenv("ULG_REPO", str(repo))

    active_path = ctx.registry_root / "active.json"
    assert reg._store.ACTIVE_JSON == active_path
    assert ctx.tmp_path in active_path.parents
    active_path.write_text("{}\n", encoding="utf-8")
    assert reg._HELD_LOCKS == {}
    assert reg._store.load_active_read().present is True
    assert reg._store.load_active_read().data == {}

    events: list[Any] = []
    monkeypatch.setattr(reg._events, "emit", lambda event: events.append(event))

    profiles = reg.cdp_lane.profile_for("x").parent
    primary = reg.cdp_lane.PRIMARY_PROFILE
    preserved = profiles / "claude-ai-chrome-profile-account-ap7-preserved"
    preserved.mkdir()
    (primary / "marker-primary-ap7").write_bytes(b"primary-ap7")
    (preserved / "marker-preserved-ap7").write_bytes(b"preserved-ap7")

    def _frame(path: Path) -> tuple:
        st = os.lstat(path)
        files = []
        if path.is_dir() and not path.is_symlink():
            for child in sorted(path.rglob("*")):
                cst = os.lstat(child)
                blob = (
                    child.read_bytes()
                    if child.is_file() and not child.is_symlink()
                    else b""
                )
                files.append(
                    (
                        child.relative_to(path).as_posix(),
                        cst.st_mode,
                        blob,
                        cst.st_ino,
                        cst.st_mtime_ns,
                        cst.st_dev,
                    )
                )
        return (st.st_mode, st.st_mtime_ns, st.st_ino, st.st_dev, tuple(files))

    primary_before = _frame(primary)
    preserved_before = _frame(preserved)
    profiles_before = {p.name for p in profiles.iterdir()}

    def _manifest(root: Path) -> tuple:
        rows = []
        for child in sorted(root.rglob("*")):
            rel = child.relative_to(root).as_posix()
            if child.is_symlink():
                rows.append((rel, "symlink", os.readlink(child)))
            elif child.is_dir():
                rows.append((rel, "dir", None))
            else:
                rows.append((rel, "file", child.read_bytes()))
        return tuple(rows)

    def _absent(path: Path) -> bool:
        if os.path.lexists(path):
            return False
        try:
            os.lstat(path)
        except FileNotFoundError:
            return True
        return False

    calls: list[int] = []
    nonce = b"ap7-p0-nonce"
    seed_error = CookieSeedError("ap7 interrupted clone")
    captured: dict[str, Any] = {}

    def boom(port: int, profile: Path) -> int:
        calls.append(1)
        fresh = json.loads(active_path.read_text(encoding="utf-8"))
        read = reg._store.load_active_read()
        assert read.present is True
        assert set(fresh) == set(read.data)
        assert len(fresh) == 1
        rid, row = next(iter(fresh.items()))
        suffix = str(row["profile_suffix"])
        assert suffix != rid
        assert suffix == Path(suffix).name
        assert suffix not in {"", ".", ".."}
        assert "/" not in suffix and "\\" not in suffix
        assert row["registration_id"] == rid
        assert row["status"] == "allocating"
        assert not seat_open(row)
        assert row.get("account_id", "default") == "default"
        assert int(row["port"]) == port
        unresolved = Path(row["profile"])
        resolved = unresolved.resolve()
        assert Path(profile).resolve() == resolved
        assert profiles.resolve() in resolved.parents
        cursor = unresolved
        while cursor != profiles:
            assert not cursor.is_symlink()
            cursor = cursor.parent
        trash = Path(reg.RECLAIM_TRASH_DIR)
        dest = trash / suffix
        assert dest != trash / "reg-ap7-unrelated"
        assert _absent(resolved)
        assert _absent(dest)
        resolved.mkdir(parents=False, exist_ok=False)
        captured["profiles_at_interrupt"] = {p.name for p in profiles.iterdir()}
        marker = resolved / "interrupted-clone.ap7"
        marker.write_bytes(nonce + b"\n" + rid.encode("utf-8"))
        frozen = _manifest(resolved)
        trash.mkdir(parents=True, exist_ok=True)
        decoy = trash / "reg-ap7-unrelated"
        decoy.write_bytes(b"decoy-ap7-unrelated")
        captured.update(
            rid=rid,
            suffix=suffix,
            profile=resolved,
            dest=dest,
            port=port,
            frozen=frozen,
            decoy_bytes=decoy.read_bytes(),
        )
        raise seed_error

    with pytest.raises(CookieSeedError) as raised:
        reg.register_lane(
            holder="ap7-holder",
            purpose="ask",
            parent_thread=None,
            account_id="default",
            launch_chrome=boom,
            is_listening=lambda _port: False,
            job=None,
        )
    assert raised.value is seed_error
    assert calls == [1]

    rid = str(captured["rid"])
    suffix = str(captured["suffix"])
    profile = Path(captured["profile"])
    dest = Path(captured["dest"])
    read = reg._store.load_active_read()
    on_disk = json.loads(active_path.read_text(encoding="utf-8"))
    assert read.present is True
    assert read.source_path == active_path
    assert read.data == {}
    assert on_disk == {}
    assert rid not in read.data
    assert rid not in on_disk
    assert _absent(profile)
    assert dest.is_dir() and not dest.is_symlink()
    assert _manifest(dest) == captured["frozen"]
    trash_names = {p.name for p in Path(reg.RECLAIM_TRASH_DIR).iterdir()}
    assert trash_names == {suffix, "reg-ap7-unrelated"}
    decoy = Path(reg.RECLAIM_TRASH_DIR) / "reg-ap7-unrelated"
    assert decoy.read_bytes() == captured["decoy_bytes"]
    assert _frame(primary) == primary_before
    assert _frame(preserved) == preserved_before
    at_interrupt = captured["profiles_at_interrupt"]
    profiles_after = {p.name for p in profiles.iterdir()}
    assert at_interrupt - profiles_after == {profile.name}
    assert profiles_after - at_interrupt == set()
    assert profiles_after == profiles_before
    assert not any(
        p.name == profile.name
        for p in Path(reg.RECLAIM_TRASH_DIR).iterdir()
        if p.name != suffix
    )
    assert any(
        getattr(event, "signal", None) == "cdp.port.alloc_failed" for event in events
    )


def test_register_lane_mints_at_sixty_three_of_sixty_four_x_clients(
    isolated_registry: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        "claude_bundles.x_display_capacity.count_x11_unix_clients",
        lambda display, proc_net_unix=None: 63,
    )
    launched: list[int] = []

    def capture_launch(port: int, profile: Path) -> int:
        launched.append(port)
        profile.mkdir(parents=True, exist_ok=True)
        return 1

    r = reg.register_lane(
        holder="a",
        launch_chrome=capture_launch,
        is_listening=lambda _p: False,
        job=None,
    )
    assert launched
    assert r.display == ":2"


def test_reattach_emits_reattached(
    isolated_registry: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    events: list[str] = []
    monkeypatch.setattr(
        reg._events,
        "emit",
        lambda event: events.append(event.signal),
    )
    r = reg.register_lane(
        holder="seat-1",
        launch_chrome=_noop_launch,
        is_listening=lambda _p: False,
        job=None,
    )
    events.clear()
    reg._release_driver_lock(r.registration_id)
    reg.reattach(r.registration_id, holder="seat-1", job=None)
    assert events == ["cdp.port.reattached"]


def test_used_ports_snapshot_includes_active(isolated_registry: Path) -> None:
    r = reg.register_lane(
        holder="a", launch_chrome=_noop_launch, is_listening=lambda _p: False, job=None
    )
    assert r.port in reg.used_ports_snapshot()


def test_process_holds_driver_lock_after_register(isolated_registry: Path) -> None:
    r = reg.register_lane(
        holder="a", launch_chrome=_noop_launch, is_listening=lambda _p: False, job=None
    )
    assert reg.process_holds_driver_lock(r.registration_id)
    reg._release_driver_lock(r.registration_id)
    assert not reg.process_holds_driver_lock(r.registration_id)


def test_is_driver_lock_held_reflects_peer(isolated_registry: Path) -> None:
    r = reg.register_lane(
        holder="a", launch_chrome=_noop_launch, is_listening=lambda _p: False, job=None
    )
    assert reg.is_driver_lock_held(r.registration_id)
    reg._release_driver_lock(r.registration_id)
    assert not reg.is_driver_lock_held(r.registration_id)


def test_registered_lane_dicts_enriched_fields(
    isolated_registry: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    r = reg.register_lane(
        holder="seat-a",
        purpose="ask",
        launch_chrome=_noop_launch,
        is_listening=lambda _p: False,
        job=None,
    )
    rows = cdp_orphans.registered_lane_dicts()
    assert len(rows) == 1
    row = rows[0]
    assert row["registration_id"] == r.registration_id
    assert row["driver_pid"] == reg._load_active()[r.registration_id]["holder_pid"]
    assert row["attached"] is True
    assert row["chrome_pid"] == FAKE_CHROME_PID


def test_hygiene_rmtree_released_profile(
    isolated_registry: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    trash = tmp_path / "reclaim-trash"
    monkeypatch.setattr(reg, "RECLAIM_TRASH_DIR", trash)
    r = reg.register_lane(
        holder="a",
        launch_chrome=_noop_launch,
        is_listening=lambda _p: False,
        job=None,
    )
    profile = r.profile
    assert profile.exists()
    reg.deregister_lane(r.registration_id)

    result = reg.hygiene_reclaim_extended(empty_trash=False)
    assert r.port in result.reclaimed_ports
    assert str(profile) in result.removed_profiles
    assert not profile.exists()
    assert any(trash.iterdir())


def test_hygiene_skips_primary_profile(
    isolated_registry: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    primary = tmp_path / "claude-ai-chrome-profile"
    primary.mkdir()
    (primary / "OptGuideOnDeviceModel").mkdir()
    monkeypatch.setattr(reg.cdp_lane, "PRIMARY_PROFILE", primary)
    monkeypatch.setattr(reg.cdp_lane, "chrome_port_for_profile", lambda _p: None)

    with reg._store.ports_lock():
        active = reg._store.load_active()
        active["dead"] = {
            "registration_id": "dead",
            "port": 9223,
            "profile_suffix": "primary",
            "profile": str(primary),
            "holder": "a",
            "status": "released",
        }
        reg._store.write_active(active)

    result = reg.hygiene_reclaim_released()
    assert primary.exists()
    assert str(primary) not in result.removed_profiles
    assert 9223 not in result.reclaimed_ports
    active = reg._load_active()
    assert "dead" in active
    assert active["dead"]["status"] == "orphaned_retry"


def test_orphan_sweep_never_primary(
    isolated_registry: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    trash = tmp_path / "reclaim-trash"
    monkeypatch.setattr(reg, "RECLAIM_TRASH_DIR", trash)
    primary = tmp_path / "profiles" / "claude-ai-chrome-profile"
    primary.mkdir(parents=True)
    orphan = primary.parent / "claude-ai-chrome-profile-reg-orphan01"
    orphan.mkdir()
    kept_primary = primary.parent / "claude-ai-chrome-profile"
    monkeypatch.setattr(reg.cdp_lane, "PRIMARY_PROFILE", kept_primary)
    monkeypatch.setattr(reg.cdp_lane, "chrome_port_for_profile", lambda _p: None)

    result = reg.hygiene_reclaim_extended(include_stale_active=False)
    assert kept_primary.exists()
    assert not orphan.exists()
    assert str(orphan) in result.removed_profiles


def test_hygiene_skips_live_profile_keeps_orphaned_retry(
    isolated_registry: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    trash = tmp_path / "reclaim-trash"
    monkeypatch.setattr(reg, "RECLAIM_TRASH_DIR", trash)
    profiles = reg.cdp_lane.profile_for("x").parent
    profile = profiles / "claude-ai-chrome-profile-reg-livebeef"
    profile.mkdir(parents=True)
    monkeypatch.setattr(
        reg.cdp_lane,
        "profile_for",
        lambda suffix: profiles / f"claude-ai-chrome-profile-{suffix}",
    )
    monkeypatch.setattr(reg.cdp_lane, "chrome_port_for_profile", lambda p: 9225)

    with reg._store.ports_lock():
        active = reg._store.load_active()
        active["live"] = {
            "registration_id": "live",
            "port": 9224,
            "profile_suffix": "reg-livebeef",
            "profile": str(profile),
            "holder": "a",
            "status": "released",
        }
        reg._store.write_active(active)

    result = reg.hygiene_reclaim_released()
    assert profile.exists()
    assert str(profile) not in result.removed_profiles
    assert 9224 not in result.reclaimed_ports
    active = reg._load_active()
    assert "live" in active
    assert active["live"]["status"] == "orphaned_retry"


def test_list_cli_emits_object_not_bare_array(
    isolated_registry: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        "claude_bundles.cdp_orphans.find_orphans",
        lambda: cdp_orphans.OrphanScanResult(
            matched=(),
            rejected=(),
            unevaluable=(),
            ports_live=0,
            ports_skipped_registered=0,
        ),
    )
    cli = (
        Path(__file__).resolve().parents[2]
        / "scripts"
        / "cortex"
        / "cdp_registry_cli.py"
    )
    proc = subprocess.run(
        [sys.executable, str(cli), "list"],
        capture_output=True,
        text=True,
        check=True,
    )
    data = json.loads(proc.stdout)
    assert isinstance(data, dict)
    assert set(data) == {"lanes", "orphans", "orphan_scan", "liveness_authority"}
    assert data["liveness_authority"] == "attachment_only"
    assert isinstance(data["lanes"], list)
    assert isinstance(data["orphans"], list)


def test_list_surface_orphan_scan_distinguishes_empty_triples_on_stdout(
    isolated_registry: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """AC-1: list-lanes orphan_scan stdout distinguishes zero-live vs all-registered."""
    reg_profile = tmp_path / "claude-ai-chrome-profile-reg-live01"

    monkeypatch.setattr(cdp_orphans, "probe_live_ports", lambda port_range=None: [])
    monkeypatch.setattr(cdp_orphans, "_registered_ports", lambda: set())
    no_live = cdp_orphans.list_surface_payload()

    monkeypatch.setattr(
        cdp_orphans,
        "probe_live_ports",
        lambda port_range=None: [
            cdp_orphans.LivePort(
                port=9229,
                profile=reg_profile,
                page_urls=(),
                has_live_cse=False,
            )
        ],
    )
    monkeypatch.setattr(cdp_orphans, "_registered_ports", lambda: {9229})
    all_registered = cdp_orphans.list_surface_payload()

    assert no_live["orphan_scan"] != all_registered["orphan_scan"]
    assert no_live["orphan_scan"]["ports_live"] == 0
    assert no_live["orphan_scan"]["ports_skipped_registered"] == 0
    assert all_registered["orphan_scan"]["ports_live"] == 1
    assert all_registered["orphan_scan"]["ports_skipped_registered"] == 1
    assert no_live["orphans"] == []
    assert all_registered["orphans"] == []


def test_orphan_scan_emits_event_every_scan(
    isolated_registry: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    reg_profile = tmp_path / "claude-ai-chrome-profile-reg-deadbeef"
    captured: list[Any] = []
    monkeypatch.setattr(
        reg._events,
        "emit",
        lambda event: captured.append(event),
    )
    monkeypatch.setattr(
        cdp_orphans,
        "probe_live_ports",
        lambda port_range=None: [
            cdp_orphans.LivePort(
                port=9229,
                profile=reg_profile,
                page_urls=(),
                has_live_cse=False,
            )
        ],
    )
    monkeypatch.setattr(cdp_orphans, "_registered_ports", lambda: set())
    monkeypatch.setattr(cdp_orphans, "_pid_listening_on", lambda _p: 4242)
    monkeypatch.setattr(cdp_orphans, "_process_uptime_s", lambda _p: 1.0)

    cdp_orphans.find_orphans()
    assert len(captured) == 1
    event = captured[0]
    assert event.signal == "cdp.port.orphan_scan"
    assert event.role == "observation"
    assert event.payload == {
        "ports_live": 1,
        "ports_skipped_registered": 0,
        "ports_examined": 1,
        "matched_count": 1,
        "rejected_count": 0,
        "unevaluable_count": 0,
        "closable_count": 0,
        "protected_count": 0,
        "reclaim_enabled": False,
    }
    assert not (isolated_registry / "registry.jsonl").exists()


def test_orphan_scan_events_distinguish_no_live_from_all_registered(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    reg_profile = tmp_path / "claude-ai-chrome-profile-reg-live01"
    captured: list[Any] = []

    def _capture(event: Any) -> None:
        captured.append(event)

    monkeypatch.setattr(reg._events, "emit", _capture)

    monkeypatch.setattr(cdp_orphans, "probe_live_ports", lambda port_range=None: [])
    monkeypatch.setattr(cdp_orphans, "_registered_ports", lambda: set())
    cdp_orphans.find_orphans()

    monkeypatch.setattr(
        cdp_orphans,
        "probe_live_ports",
        lambda port_range=None: [
            cdp_orphans.LivePort(
                port=9229,
                profile=reg_profile,
                page_urls=(),
                has_live_cse=False,
            )
        ],
    )
    monkeypatch.setattr(cdp_orphans, "_registered_ports", lambda: {9229})
    cdp_orphans.find_orphans()

    assert len(captured) == 2
    no_live_event, all_registered_event = captured
    assert no_live_event.signal == "cdp.port.orphan_scan"
    assert all_registered_event.signal == "cdp.port.orphan_scan"
    assert no_live_event.payload != all_registered_event.payload
    assert no_live_event.payload["ports_live"] == 0
    assert all_registered_event.payload["ports_live"] == 1
    assert all_registered_event.payload["ports_skipped_registered"] == 1


def test_hygiene_reclaim_success_log_carries_reclaimed_not_stale_status(
    isolated_registry: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    trash = tmp_path / "reclaim-trash"
    monkeypatch.setattr(reg, "RECLAIM_TRASH_DIR", trash)
    profiles = reg.cdp_lane.profile_for("x").parent
    profile = profiles / "claude-ai-chrome-profile-reg-stalebeef"
    profile.mkdir(parents=True)
    monkeypatch.setattr(
        reg.cdp_lane,
        "profile_for",
        lambda suffix: profiles / f"claude-ai-chrome-profile-{suffix}",
    )
    monkeypatch.setattr(reg.cdp_lane, "chrome_port_for_profile", lambda _p: None)

    with reg._store.ports_lock():
        active = reg._store.load_active()
        active["stale"] = {
            "registration_id": "stale",
            "port": 9224,
            "profile_suffix": "reg-stalebeef",
            "profile": str(profile),
            "holder": "a",
            "status": "orphaned_retry",
        }
        reg._store.write_active(active)

    reg.hygiene_reclaim_released()
    lines = (
        (isolated_registry / "registry.jsonl")
        .read_text(encoding="utf-8")
        .strip()
        .splitlines()
    )
    reclaim_lines = [
        json.loads(line)
        for line in lines
        if json.loads(line)["event"] == "hygiene_reclaim"
    ]
    assert len(reclaim_lines) == 1
    record = reclaim_lines[0]
    assert record["status"] == "reclaimed"
    assert record["profile_removed"] is True
    assert "orphaned_retry" not in record.values()


def test_bind_session_address_survives_release(isolated_registry: Path) -> None:
    r = reg.register_lane(
        holder="a",
        launch_chrome=_noop_launch,
        is_listening=lambda _p: False,
        job=None,
    )
    url = "https://claude.ai/cowork/cse_bindTest001"
    assert reg.bind_session_address(r.registration_id, chat_url=url, execution_id="e1")
    assert reg.chat_url_for_registration(r.registration_id) == url
    # kill=False is intentional retention (listable ``retained``), not released.
    reg.deregister_lane(r.registration_id, kill=False)
    row = reg._store.load_active()[r.registration_id]
    assert row["status"] == "retained"
    assert row["chat_url"] == url
    assert reg.chat_url_for_registration(r.registration_id) == url


def test_backfill_orphaned_retry_chat_urls_verdict(
    isolated_registry: Path,
) -> None:
    with reg._store.ports_lock():
        active = reg._store.load_active()
        active["or-scrape"] = {
            "registration_id": "or-scrape",
            "port": 9223,
            "profile_suffix": "reg-or1",
            "holder": "a",
            "status": "orphaned_retry",
        }
        active["or-empty"] = {
            "registration_id": "or-empty",
            "port": 9224,
            "profile_suffix": "reg-or2",
            "holder": "a",
            "status": "orphaned_retry",
        }
        active["or-bound"] = {
            "registration_id": "or-bound",
            "port": 9225,
            "profile_suffix": "reg-or3",
            "holder": "a",
            "status": "orphaned_retry",
            "chat_url": "https://claude.ai/cowork/cse_alreadyBound",
        }
        reg._store.write_active(active)

    scrape_url = "https://claude.ai/cowork/cse_scraped001"

    def _probe(port: int) -> list[str]:
        if port == 9223:
            return [scrape_url]
        return ["chrome://newtab/"]

    dry = reg.backfill_orphaned_retry_chat_urls(dry_run=True, probe_urls=_probe)
    assert dry["counts"]["already_bound"] == 1
    assert dry["counts"]["scrape_recoverable"] == 1
    assert dry["counts"]["irreversible_no_url"] == 1
    assert dry["counts"]["scrape_bound"] == 0

    wet = reg.backfill_orphaned_retry_chat_urls(dry_run=False, probe_urls=_probe)
    assert wet["counts"]["scrape_bound"] == 1
    assert wet["counts"]["irreversible_no_url"] == 1
    assert reg.chat_url_for_registration("or-scrape") == scrape_url


def test_reserve_allocating_row_cross_account_does_not_join(
    isolated_registry: Path,
) -> None:
    from claude_bundles.cdp_registry.lifecycle import (
        _join_target,
        reserve_allocating_row,
    )

    parent = "20695-xacct"
    seeded_id = "alloc-account-2"
    reg._store.write_active(
        {
            seeded_id: {
                "registration_id": seeded_id,
                "port": 9223,
                "profile_suffix": "account-2",
                "profile": str(isolated_registry / "profile-a2"),
                "holder": "operator-seat",
                "purpose": "operator-proxy",
                "mission_kind": "root",
                "parent_thread": parent,
                "status": "allocating",
                "account_id": "account-2",
                "chrome_pid": None,
                "holder_pid": None,
                "started_at": 1.0,
            }
        }
    )
    reg._claim_driver_lock(seeded_id)

    active = reg._load_active()
    assert _join_target(active, parent, account_id="default") is None
    assert _join_target(active, parent, account_id="account-2") is not None

    row, minted = reserve_allocating_row(
        holder="operator-seat",
        purpose="operator-proxy",
        mission_kind="root",
        parent_thread=parent,
        listen=lambda _port: False,
        launch=False,
        account_id="default",
        job=None,
    )
    assert minted is True
    assert row["registration_id"] != seeded_id
    assert row.get("account_id") == "default"

    joined_row, joined = reserve_allocating_row(
        holder="operator-seat",
        purpose="operator-proxy",
        mission_kind="root",
        parent_thread=parent,
        listen=lambda _port: False,
        launch=False,
        account_id="account-2",
        job=None,
    )
    assert joined is False
    assert joined_row["registration_id"] == seeded_id


def test_allocating_row_strips_seat_fields_and_rollback_drops_it(
    isolated_registry: Path,
) -> None:
    from claude_bundles.cdp_registry.lifecycle import (
        _rollback_allocating,
        reserve_allocating_row,
    )

    def boom(port: int, profile: Path) -> int:
        raise RuntimeError("chrome fail")

    row, minted = reserve_allocating_row(
        holder="a",
        purpose="operator-proxy",
        mission_kind="root",
        parent_thread="p-seat",
        listen=lambda _port: False,
        carry={
            "seat_lane": "p-seat",
            "seat_bound_at": 1.0,
            "seat_closed_at": None,
        },
        job=None,
    )
    assert minted is True
    stored = reg._load_active()[row["registration_id"]]
    assert "seat_lane" not in stored
    assert "seat_bound_at" not in stored
    assert "seat_closed_at" not in stored
    with pytest.raises(RuntimeError, match="chrome fail"):
        boom(int(row["port"]), Path(str(row["profile"])))
    _rollback_allocating(str(row["registration_id"]))
    active = json.loads((isolated_registry / "active.json").read_text(encoding="utf-8"))
    assert row["registration_id"] not in active


_RC1_CHILD_SNIPPET = """
import os
import sys
from pathlib import Path

os.environ.setdefault("CDP_REGISTRY_HOME", sys.argv[1])
repo = Path(sys.argv[2])
sys.path[:0] = [str(repo), str(repo / "libs")]
os.environ.setdefault("CDP_REGISTRY_SEAT_AUTHORITY", "1")

from claude_bundles import cdp_registry as reg

reg.PORT_RANGE = range(19100, 19110)
profiles = Path(sys.argv[3])
reg.cdp_lane.profile_for = lambda suffix: profiles / f"claude-ai-chrome-profile-{suffix}"
reg.cdp_lane.is_listening = lambda _p: False
reg.cdp_lane.chrome_port_for_profile = lambda _p: None

mode = sys.argv[4]
holder = sys.argv[5]
parent = sys.argv[6]

if mode == "exit_in_launch":
    def _launch(port, profile):
        profile.mkdir(parents=True, exist_ok=True)
        os._exit(0)
    reg.register_lane(
        holder=holder,
        purpose="operator-proxy",
        mission_kind="root",
        parent_thread=parent,
        launch_chrome=_launch,
        is_listening=lambda _p: False,
        job=None,
    )
elif mode == "second":
    reg.register_lane(
        holder=holder,
        purpose="operator-proxy",
        mission_kind="root",
        parent_thread=parent,
        launch_chrome=lambda port, profile: (
            profile.mkdir(parents=True, exist_ok=True) or 99001
        ),
        job=None,
        is_listening=lambda _p: False,
    )
"""


def test_rc1_fresh_register_after_holder_exit_reclaims_stranded_allocating(
    g1_registry_isolation,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """RC1-a: a new OS process must not leave two join-group registrations."""
    ctx = g1_registry_isolation
    repo = Path(__file__).resolve().parents[2]
    profiles = reg.cdp_lane.profile_for("rc1-snippet").parent
    env = os.environ.copy()
    env["CDP_REGISTRY_HOME"] = str(ctx.registry_root)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["CDP_REGISTRY_SEAT_AUTHORITY"] = "1"
    parent = "brg-rc1-parent"
    holder = "brg-rc1-holder"
    base_argv = [
        sys.executable,
        "-c",
        _RC1_CHILD_SNIPPET,
        str(ctx.registry_root),
        str(repo),
        str(profiles),
    ]
    subprocess.run(
        [*base_argv, "exit_in_launch", holder, parent],
        env=env,
        check=False,
        timeout=30,
    )
    active_after_p1 = reg._load_active()
    assert len(active_after_p1) == 1
    stranded_rid = next(iter(active_after_p1))
    assert active_after_p1[stranded_rid]["status"] == "allocating"
    subprocess.run(
        [*base_argv, "second", holder, parent],
        env=env,
        check=True,
        timeout=30,
    )
    active_after_p3 = reg._load_active()
    assert len(active_after_p3) == 1
    only_rid = next(iter(active_after_p3))
    assert only_rid != stranded_rid or active_after_p3[only_rid]["status"] == "active"
    log = (ctx.registry_root / "registry.jsonl").read_text(encoding="utf-8")
    assert log.count('"event": "allocating"') <= 2


def test_rc1_prune_keeps_live_active_child(
    isolated_registry: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """RC1-c: prune must not evict an active row whose Chrome is listening."""
    from claude_bundles.cdp_registry.lifecycle import prune_superseded_lane_hosts

    listen_ports: set[int] = {9224}

    monkeypatch.setattr(reg.cdp_lane, "is_listening", lambda port: port in listen_ports)

    async def _fake_seal(_rid: str) -> None:
        return None

    monkeypatch.setattr(
        "cdp_ask.cse_session_harvest.seal_predecessor_cse_to_tape",
        _fake_seal,
    )
    monkeypatch.setattr(
        "services.git_integration_worker.cse_session_holders.release_holder_remote",
        lambda **_k: None,
    )
    monkeypatch.setattr(
        "claude_bundles.cse_provenance.append_episode",
        lambda **_k: None,
    )

    reg._store.write_active(
        {
            "stranded-alloc": {
                "registration_id": "stranded-alloc",
                "port": 9223,
                "profile_suffix": "reg-stranded",
                "holder": "h",
                "status": "allocating",
                "chrome_pid": None,
                "holder_pid": 999999,
                "parent_thread": "lane-rc1",
                "purpose": "operator-proxy",
                "started_at": 1.0,
            },
            "live-active": {
                "registration_id": "live-active",
                "port": 9224,
                "profile_suffix": "reg-live",
                "holder": "h",
                "status": "active",
                "chrome_pid": 99001,
                "root_starttime_ticks": 1,
                "scope_unit": "session",
                "parent_thread": "lane-rc1",
                "purpose": "operator-proxy",
                "seat_lane": "lane-rc1",
                "seat_bound_at": 2.0,
                "seat_closed_at": 3.0,
                "started_at": 2.0,
            },
        }
    )
    detached = prune_superseded_lane_hosts("lane-rc1")
    active = reg._load_active()
    assert "live-active" in active
    assert active["live-active"]["status"] == "active"
    assert "live-active" not in detached


def test_prune_superseded_lane_hosts_exported_from_package() -> None:
    """RC1-d: public package surface exposes prune_superseded_lane_hosts."""
    from claude_bundles import cdp_registry
    from claude_bundles.cdp_registry.lifecycle import (
        prune_superseded_lane_hosts as lifecycle_prune,
    )

    assert cdp_registry.prune_superseded_lane_hosts is lifecycle_prune


def test_stranded_allocating_reclaim_moves_reg_profile(
    isolated_registry: Path,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    from claude_bundles.cdp_registry import lifecycle as lc

    monkeypatch.setattr(lc, "_holder_process_identity_dead", lambda _rid, _row: True)
    trash = tmp_path / "reclaim-trash"
    trash.mkdir()
    monkeypatch.setattr(reg, "RECLAIM_TRASH_DIR", trash)
    profile = reg.cdp_lane.profile_for("reg-strand-prof")
    profile.mkdir(parents=True)
    rid = "strand-profile-rid"
    reg._store.write_active(
        {
            rid: {
                "registration_id": rid,
                "port": 9223,
                "profile_suffix": "reg-strand-prof",
                "profile": str(profile),
                "holder": "h",
                "status": "allocating",
                "chrome_pid": None,
                "holder_pid": 999999,
                "parent_thread": "lane-r6-f1",
                "started_at": 1.0,
            }
        }
    )
    lc._reclaim_stranded_allocating_rows(lambda _port: False)
    assert rid not in reg._load_active()
    assert not profile.exists()
    assert (trash / "reg-strand-prof").is_dir()


def test_unheld_alive_allocating_join_raises_without_second_mint(
    isolated_registry: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from claude_bundles.cdp_registry import lifecycle as lc

    rid = "unheld-join-rid"
    row = {
        "registration_id": rid,
        "port": 9223,
        "profile_suffix": "reg-unheld",
        "profile": str(reg.cdp_lane.profile_for("reg-unheld")),
        "holder": "h",
        "status": "allocating",
        "chrome_pid": None,
        "holder_pid": os.getpid(),
        "holder_starttime_ticks": 1,
        "parent_thread": "lane-r6-f2",
        "purpose": "operator-proxy",
        "mission_kind": "root",
        "started_at": 1.0,
    }
    reg._store.write_active({rid: row})
    monkeypatch.setattr(lc, "_JOIN_UNHELD_ALIVE_GRACE_S", 0.05)
    monkeypatch.setattr(lc, "process_holds_driver_lock", lambda _rid: False)
    monkeypatch.setattr(lc, "is_driver_lock_held", lambda _rid: False)
    monkeypatch.setattr(lc, "_holder_process_identity_dead", lambda _rid, _row: False)
    monkeypatch.setattr(lc.time, "sleep", lambda _s: None)
    clock = [0.0]

    def _mono() -> float:
        clock[0] += 0.02
        return clock[0]

    monkeypatch.setattr(lc.time, "monotonic", _mono)
    mint_calls: list[bool] = []

    def _no_mint(**kwargs: object) -> reg.Registration:
        mint_calls.append(bool(kwargs.get("join", True)))
        raise AssertionError("must not mint on unheld-alive grace expiry")

    monkeypatch.setattr(lc, "_mint_after_join", _no_mint)
    with pytest.raises(lc.UnheldAllocatingJoinExceeded):
        lc._wait_for_joined_row(
            row,
            holder="joiner",
            purpose="operator-proxy",
            mission_kind="root",
            parent_thread="lane-r6-f2",
            listen=lambda _p: False,
            launch_fn=_noop_launch,
            joined=None,
            job=None,
        )
    assert mint_calls == []
    assert len(reg._load_active()) == 1


def test_dead_holder_live_chrome_keeps_allocating_row_and_mints(
    isolated_registry: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """25887 reviews: dead holder + live Chrome child keeps the row; joiner mints anew."""
    from claude_bundles.cdp_registry import lifecycle as lc

    rid = "live-chrome-alloc"
    port = 9223
    row = {
        "registration_id": rid,
        "port": port,
        "profile_suffix": "reg-live-chrome",
        "profile": str(reg.cdp_lane.profile_for("reg-live-chrome")),
        "holder": "h",
        "status": "allocating",
        "chrome_pid": FAKE_CHROME_PID,
        "root_starttime_ticks": 1,
        "scope_unit": "session",
        "holder_pid": 999999,
        "parent_thread": "lane-r6-f3",
        "purpose": "operator-proxy",
        "mission_kind": "root",
        "started_at": 1.0,
    }
    reg._store.write_active({rid: dict(row)})
    lc._reclaim_stranded_allocating_rows(lambda p: p == port)
    assert rid in reg._load_active()
    mint_join: list[bool] = []

    def _fake_mint(**kwargs: object) -> reg.Registration:
        mint_join.append(bool(kwargs.get("join", True)))
        second_id = "minted-second-rid"
        active = reg._load_active()
        active[second_id] = {
            "registration_id": second_id,
            "port": 9224,
            "profile_suffix": "reg-second",
            "profile": str(reg.cdp_lane.profile_for("reg-second")),
            "holder": "joiner",
            "status": "active",
            "chrome_pid": FAKE_CHROME_PID,
            "parent_thread": "lane-r6-f3",
        }
        reg._store.write_active(active)
        return reg._row_to_registration(active[second_id])

    monkeypatch.setattr(lc, "_mint_after_join", _fake_mint)
    monkeypatch.setattr(lc, "_holder_process_identity_dead", lambda _rid, _row: True)
    monkeypatch.setattr(lc, "_chrome_child_live", lambda _row, _listen: True)
    out = lc._wait_for_joined_row(
        row,
        holder="joiner",
        purpose="operator-proxy",
        mission_kind="root",
        parent_thread="lane-r6-f3",
        listen=lambda p: p == port,
        launch_fn=_noop_launch,
        joined=None,
        job=None,
    )
    assert mint_join == [False]
    assert rid in reg._load_active()
    assert out.registration_id == "minted-second-rid"
