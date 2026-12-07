"""Offline checks that the browser census counts claude.ai, other-site and blank page tabs on each fixed Chrome debugging port without opening any socket."""

from __future__ import annotations

import json
import tomllib
from pathlib import Path
from typing import Any

import pytest
from browser_governance.census import (
    _BUILTIN_FIXED_PORT_LANES,
    _classify_page_url,
    collect_fixed_port_tab_inventory,
    run_census_and_emit,
)

_COMMITTED_PINS = (
    Path(__file__).resolve().parents[3] / "services" / "jupiter-cdp" / "pins.toml"
)
_EXPECTED_PORTS = (9222, 9250, 9260, 9270, 9280, 9290, 9360)


def _lane_rows_from_pins(path: Path) -> list[tuple[str, int, str]]:
    with path.open("rb") as handle:
        data = tomllib.load(handle)
    lanes = data["lanes"]
    rows: list[tuple[str, int, str]] = []
    for name, raw in lanes.items():
        rows.append((name, int(raw["port"]), str(raw["display"])))
    rows.sort(key=lambda r: r[1])
    return rows


def _target(
    *,
    type_: str = "page",
    url: str = "about:blank",
) -> dict[str, Any]:
    return {"type": type_, "url": url}


def _census_fixture_9222() -> list[dict[str, Any]]:
    pages: list[dict[str, Any]] = []
    pages += [_target(url="https://claude.ai/plugins/yours") for _ in range(11)]
    pages += [
        _target(url="https://claude.ai/chat/aa"),
        _target(url="https://claude.ai/chat/bb"),
    ]
    pages += [
        _target(url="https://claude.ai/code/cc"),
        _target(url="https://claude.ai/code/dd"),
    ]
    pages += [_target(url="https://claude.ai/new"), _target(url="https://claude.ai/new")]
    pages += [_target(url="https://claude.ai/duet")]
    pages += [
        _target(
            url="https://myaccount.edfinancial.studentaid.gov/Error/SessionTimeout"
        )
        for _ in range(3)
    ]
    pages += [
        _target(
            url="https://myaccount.edfinancial.studentaid.gov/Inbox/GetDocument?id=x"
        )
        for _ in range(2)
    ]
    pages += [_target(url="https://myaccount.pge.com/")]
    pages += [_target(url="https://chatgpt.com/plugins")]
    pages += [_target(url="chrome://newtab/")]
    non_pages = [
        _target(type_="iframe", url="https://claude.ai/plugins/frame"),
        _target(type_="service_worker", url="https://claude.ai/sw.js"),
        _target(type_="other", url=""),
    ]
    return pages + non_pages


def _fetch_map(
    mapping: dict[int, list[dict[str, Any]] | None],
) -> Any:
    def _fetch(host: str, port: int, *, timeout: float = 0.8) -> list[dict[str, Any]] | None:
        return mapping.get(port)

    return _fetch


def test_pins_toml_lanes_from_ulg_repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = tmp_path / "ulg"
    pins_dst = repo / "services" / "jupiter-cdp"
    pins_dst.mkdir(parents=True)
    pins_dst.joinpath("pins.toml").write_bytes(_COMMITTED_PINS.read_bytes())
    monkeypatch.setenv("ULG_REPO", str(repo))
    monkeypatch.setattr(
        "browser_governance.census._fetch_fixed_port_cdp_json_list",
        _fetch_map({port: [] for port in _EXPECTED_PORTS}),
    )
    inv = collect_fixed_port_tab_inventory()
    assert inv["ports_source"] == "pins.toml"
    assert set(inv["ports"].keys()) == {str(p) for p in _EXPECTED_PORTS}
    for name, port, display in _lane_rows_from_pins(_COMMITTED_PINS):
        rec = inv["ports"][str(port)]
        assert rec["lane"] == name
        assert rec["display"] == display
    assert "doordash" not in json.dumps(inv)
    assert "url_policy" not in json.dumps(inv)


def test_census_fixture_port_9222_counts(monkeypatch: pytest.MonkeyPatch) -> None:
    payload = _census_fixture_9222()
    monkeypatch.setattr(
        "browser_governance.census._resolve_fixed_port_lanes",
        lambda lanes=None: (
            "pins.toml",
            [("fleet", 9222, ":2")],
        ),
    )
    monkeypatch.setattr(
        "browser_governance.census._fetch_fixed_port_cdp_json_list",
        lambda host, port, timeout=0.8: payload if port == 9222 else [],
    )
    rec = collect_fixed_port_tab_inventory()["ports"]["9222"]
    assert rec["page_targets"] == 26
    assert rec["claude_ai"] == 18
    assert rec["non_claude_ai"] == 7
    assert rec["blank"] == 1
    assert rec["targets"] == 29
    assert rec["claude_ai_by_section"] == {
        "plugins": 11,
        "chat": 2,
        "code": 2,
        "new": 2,
        "duet": 1,
    }
    assert rec["non_claude_ai_hosts"] == {
        "myaccount.edfinancial.studentaid.gov": 5,
        "myaccount.pge.com": 1,
        "chatgpt.com": 1,
    }


@pytest.mark.parametrize(
    ("url", "bucket", "host_key"),
    [
        ("about:blank", "blank", None),
        ("", "blank", None),
        ("https://CLAUDE.AI/chat/x", "claude_ai", None),
        ("https://claude.ai./new", "claude_ai", None),
        ("https://claude.ai../new", "claude_ai", None),
        ("https://www.claude.ai/new", "claude_ai", None),
        ("http://claude.ai/", "non_claude_ai", "claude.ai"),
        ("https://claude.ai@example.com/", "non_claude_ai", "example.com"),
        ("https://claude.ai.example.com/", "non_claude_ai", "claude.ai.example.com"),
        (r"https://example.com\@claude.ai/", "non_claude_ai", "unparseable"),
        ("https://[claude.ai/", "non_claude_ai", "unparseable"),
        ("chrome://settings/", "non_claude_ai", "settings"),
        ("data:text/html,x", "non_claude_ai", "data:"),
    ],
)
def test_classification_table(url: str, bucket: str, host_key: str | None) -> None:
    got_bucket, _section, got_host = _classify_page_url(url)
    assert got_bucket == bucket
    if host_key is not None:
        assert got_host == host_key


def test_privacy_no_secrets_in_json(monkeypatch: pytest.MonkeyPatch) -> None:
    urls = [
        "https://example.com/secret/path?token=abc",
        "https://claude.ai/chat/0123abcd",
        "https://claude.ai/0123456789abcdef0123456789abcdef",
    ]
    monkeypatch.setattr(
        "browser_governance.census._resolve_fixed_port_lanes",
        lambda lanes=None: ("builtin", [("fleet", 9222, ":2")]),
    )
    monkeypatch.setattr(
        "browser_governance.census._fetch_fixed_port_cdp_json_list",
        lambda host, port, timeout=0.8: [_target(url=u) for u in urls],
    )
    dumped = json.dumps(collect_fixed_port_tab_inventory())
    for forbidden in ("secret", "token", "abc", "0123abcd", "0123456789abcdef"):
        assert forbidden not in dumped
    sections = collect_fixed_port_tab_inventory()["ports"]["9222"]["claude_ai_by_section"]
    assert sections == {"chat": 1, "other": 1}


def test_one_port_dead_others_live(monkeypatch: pytest.MonkeyPatch) -> None:
    lane_rows = [("fleet", 9222, ":2"), ("messages", 9250, ":3")]

    def _fetch(host: str, port: int, *, timeout: float = 0.8) -> list[dict[str, Any]] | None:
        if port == 9222:
            return None
        return [_target(url="https://claude.ai/new")]

    monkeypatch.setattr(
        "browser_governance.census._resolve_fixed_port_lanes",
        lambda lanes=None, rows=lane_rows: ("builtin", rows),
    )
    monkeypatch.setattr(
        "browser_governance.census._fetch_fixed_port_cdp_json_list", _fetch
    )
    inv = collect_fixed_port_tab_inventory()
    assert inv["ports"]["9222"]["live"] is False
    assert inv["ports"]["9222"]["page_targets"] == 0
    assert inv["ports"]["9250"]["live"] is True
    assert inv["ports"]["9250"]["page_targets"] == 1
    assert inv["totals"]["page_targets"] == 1
    assert inv["totals"]["claude_ai"] == 1
    assert inv["totals"]["ports_live"] == 1


def test_builtin_fallback_when_pins_unavailable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("ULG_REPO", raising=False)
    monkeypatch.setattr(
        "browser_governance.census._fetch_fixed_port_cdp_json_list",
        _fetch_map({port: [] for port in _EXPECTED_PORTS}),
    )
    inv = collect_fixed_port_tab_inventory()
    assert inv["ports_source"] == "builtin"
    assert set(inv["ports"].keys()) == {str(p) for p in _EXPECTED_PORTS}
    committed = _lane_rows_from_pins(_COMMITTED_PINS)
    builtin_set = {(n, p, d) for n, p, d in _BUILTIN_FIXED_PORT_LANES}
    assert builtin_set == set(committed)


@pytest.mark.parametrize(
    "pins_body",
    [
        None,
        "not valid {{{ tom",
        "[lanes.empty]\n",
    ],
)
def test_builtin_when_pins_bad(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, pins_body: str | None) -> None:
    repo = tmp_path / "ulg"
    pins_dir = repo / "services" / "jupiter-cdp"
    pins_dir.mkdir(parents=True)
    if pins_body is None:
        pass
    else:
        pins_dir.joinpath("pins.toml").write_text(pins_body, encoding="utf-8")
    monkeypatch.setenv("ULG_REPO", str(repo))
    monkeypatch.setattr(
        "browser_governance.census._fetch_fixed_port_cdp_json_list",
        _fetch_map({port: [] for port in _EXPECTED_PORTS}),
    )
    assert collect_fixed_port_tab_inventory()["ports_source"] == "builtin"


def test_run_census_and_emit_attaches_fixed_port_tabs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ULG_BROWSER_CENSUS_ENABLED", "1")
    monkeypatch.setattr(
        "browser_governance.census.collect_local_browser_census",
        lambda **_: {
            "host": "jupiter",
            "mem_available_mib": 1.0,
            "swap_free_mib": None,
            "swap_total_mib": None,
            "disk_free_gib": 1.0,
            "inode_free_pct": 1.0,
            "total_pss_mib": None,
            "total_rss_mib": None,
            "cdp_ports_live": 0,
            "cdp_page_targets": 0,
            "profile_count": 0,
            "unowned_profile_count": 0,
            "duplicate_owner_count": 0,
            "duplicate_owner_profiles": [],
            "details": {},
        },
    )
    sample = {"ports_source": "builtin", "ports": {}, "totals": {"ports_live": 0}}
    monkeypatch.setattr(
        "browser_governance.census.collect_fixed_port_tab_inventory",
        lambda **_: sample,
    )
    emitted: list[Any] = []
    monkeypatch.setattr(
        "browser_governance.census.emit_browser_event",
        lambda event, **_: emitted.append(event) or True,
    )
    out = run_census_and_emit(source="unit")
    assert out is not None
    assert out["details"]["fixed_port_tabs"] == sample
    assert emitted[0].payload["details"]["fixed_port_tabs"] == sample


def test_run_census_inventory_error_still_emits(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ULG_BROWSER_CENSUS_ENABLED", "1")

    def _boom(**_: Any) -> dict[str, Any]:
        raise ValueError("inventory failed")

    monkeypatch.setattr(
        "browser_governance.census.collect_local_browser_census",
        lambda **_: {
            "host": "jupiter",
            "mem_available_mib": 1.0,
            "swap_free_mib": None,
            "swap_total_mib": None,
            "disk_free_gib": 1.0,
            "inode_free_pct": 1.0,
            "total_pss_mib": None,
            "total_rss_mib": None,
            "cdp_ports_live": 0,
            "cdp_page_targets": 0,
            "profile_count": 0,
            "details": {},
        },
    )
    monkeypatch.setattr(
        "browser_governance.census.collect_fixed_port_tab_inventory", _boom
    )
    emitted: list[Any] = []
    monkeypatch.setattr(
        "browser_governance.census.emit_browser_event",
        lambda event, **_: emitted.append(event) or True,
    )
    out = run_census_and_emit()
    assert out["details"]["fixed_port_tabs"] == {"error": "ValueError"}
    assert emitted[0].payload["details"]["fixed_port_tabs"] == {"error": "ValueError"}
