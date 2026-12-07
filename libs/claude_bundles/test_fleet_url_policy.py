"""Fleet CDP tab URL policy on standing port :9222 (BRG tab governance)."""

from __future__ import annotations

import tomllib
from pathlib import Path
from unittest.mock import patch

import pytest

from claude_bundles import cdp_lane

_REPO = Path(__file__).resolve().parents[2]
_PINS = _REPO / "services" / "jupiter-cdp" / "pins.toml"

_FLEET_REFUSED_URLS = (
    "https://example.com/",
    "http://claude.ai/",
    "https://claude.ai@example.com/",
    "https://claude.ai.example.com/",
    "https://grok.com/c/x",
    "chrome://newtab/",
    "about:srcdoc",
    "",
    "https://example.com\\@claude.ai/",
    "https://ex\tample.com@claude.ai/",
    "https://[claude.ai/",
)

_FLEET_ALLOWED_URLS = (
    "about:blank",
    "https://claude.ai/new",
    "https://CLAUDE.AI/chat/x",
    "https://claude.ai./new",
    "https://www.claude.ai/new",
)

pytestmark = pytest.mark.offline


def _write_pins(tmp_path: Path, body: str) -> None:
    pins_dir = tmp_path / "services" / "jupiter-cdp"
    pins_dir.mkdir(parents=True)
    (pins_dir / "pins.toml").write_text(body, encoding="utf-8")


_MINIMAL_FLEET_PINS = """\
[lanes.fleet]
port = 9222
display = ":2"
profile = "~/.gateway/claude-ai-chrome-profile"
standing = true
lapsed_url_prefixes = []
extra_args = []

[lanes.general-web]
port = 9360
display = ":3"
profile = "~/.gateway/general-web-chrome-profile"
standing = true
lapsed_url_prefixes = []
extra_args = ["--ozone-platform=x11"]

[url_policy.fleet]
allowed_hosts = ["claude.ai"]
refer_to_lane = "general-web"
"""


@pytest.fixture
def ulg_repo_pins(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    _write_pins(tmp_path, _MINIMAL_FLEET_PINS)
    monkeypatch.setenv("ULG_REPO", str(tmp_path))
    return tmp_path


@pytest.mark.parametrize("url", _FLEET_REFUSED_URLS)
def test_fleet_port_refuses_url_without_cdp_call(url: str, ulg_repo_pins: Path) -> None:
    with patch.object(cdp_lane, "_cdp_http_json") as http_json:
        with pytest.raises(cdp_lane.FleetUrlRefused):
            cdp_lane.open_cdp_tab_target(9222, url)
        http_json.assert_not_called()


@pytest.mark.parametrize("url", _FLEET_ALLOWED_URLS)
def test_fleet_port_allows_url_via_cdp_put(url: str, ulg_repo_pins: Path) -> None:
    with patch.object(
        cdp_lane, "_cdp_http_json", return_value={"id": "tgt-1"}
    ) as http_json:
        tid = cdp_lane.open_cdp_tab_target(9222, url)
        assert tid == "tgt-1"
        http_json.assert_called_once()
        args, kwargs = http_json.call_args
        assert args[0] == 9222
        assert args[1].startswith("/json/new?")
        assert kwargs.get("method") == "PUT"


@pytest.mark.parametrize("port", (9230, 9360))
def test_non_fleet_ports_open_example_com_unchanged(port: int, ulg_repo_pins: Path) -> None:
    with patch.object(
        cdp_lane, "_cdp_http_json", return_value={"id": f"tgt-{port}"}
    ) as http_json:
        tid = cdp_lane.open_cdp_tab_target(port, "https://example.com/")
        assert tid == f"tgt-{port}"
        http_json.assert_called_once()
        assert http_json.call_args[0][0] == port
        assert http_json.call_args.kwargs.get("method") == "PUT"


def test_fleet_url_refused_is_lane_error_with_refer_fields(ulg_repo_pins: Path) -> None:
    with patch.object(cdp_lane, "_cdp_http_json"):
        with pytest.raises(cdp_lane.FleetUrlRefused) as excinfo:
            cdp_lane.open_cdp_tab_target(
                9222, "https://example.com/secret?token=abc"
            )
    err = excinfo.value
    assert isinstance(err, cdp_lane.LaneError)
    assert err.refer_cdp_url == "http://127.0.0.1:9360"
    assert err.refer_lane == "general-web"
    msg = str(err)
    assert "9222" in msg
    assert "claude.ai" in msg
    assert "general-web" in msg
    assert "http://127.0.0.1:9360" in msg
    assert "/secret" not in msg
    assert "token=abc" not in msg


@pytest.mark.parametrize(
    "pins_body,unset_ulg",
    [
        ("", True),
        ("", False),
        ("not valid toml {{{", False),
        (
            "[lanes.fleet]\nport = 9222\n\n[lanes.general-web]\nport = 9360\n",
            False,
        ),
        (
            _MINIMAL_FLEET_PINS.replace(
                'refer_to_lane = "general-web"', 'refer_to_lane = "missing-lane"'
            ),
            False,
        ),
    ],
)
def test_builtin_policy_when_pins_unavailable(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    pins_body: str,
    unset_ulg: bool,
) -> None:
    if unset_ulg:
        monkeypatch.delenv("ULG_REPO", raising=False)
    else:
        if pins_body:
            _write_pins(tmp_path, pins_body)
            monkeypatch.setenv("ULG_REPO", str(tmp_path))
        else:
            monkeypatch.setenv("ULG_REPO", str(tmp_path / "missing"))
    with patch.object(cdp_lane, "_cdp_http_json"):
        with pytest.raises(cdp_lane.FleetUrlRefused):
            cdp_lane.open_cdp_tab_target(9222, "https://example.com/")


def test_builtin_default_matches_committed_pins_policy() -> None:
    builtin = cdp_lane.builtin_fleet_url_policy()
    committed = cdp_lane.fleet_url_policy_from_committed_pins()
    assert committed is not None
    assert builtin == committed


def test_extra_allowed_host_in_pins_permits_grok(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    body = _MINIMAL_FLEET_PINS.replace(
        'allowed_hosts = ["claude.ai"]',
        'allowed_hosts = ["claude.ai", "grok.com"]',
    )
    _write_pins(tmp_path, body)
    monkeypatch.setenv("ULG_REPO", str(tmp_path))
    with patch.object(
        cdp_lane, "_cdp_http_json", return_value={"id": "grok-tab"}
    ) as http_json:
        tid = cdp_lane.open_cdp_tab_target(9222, "https://grok.com/c/x")
        assert tid == "grok-tab"
        http_json.assert_called_once()


@pytest.mark.offline
def test_committed_pins_has_url_policy_fleet() -> None:
    with _PINS.open("rb") as f:
        table = tomllib.load(f)
    policy = table["url_policy"]["fleet"]
    assert policy["allowed_hosts"] == ["claude.ai"]
    assert policy["refer_to_lane"] == "general-web"


@pytest.mark.parametrize(
    "url",
    ("example.com/secret?token=abc", "https://[claude.ai/secret?token=abc"),
)
def test_refusal_message_omits_path_when_host_unparsable(
    url: str, ulg_repo_pins: Path
) -> None:
    with patch.object(cdp_lane, "_cdp_http_json") as http_json:
        with pytest.raises(cdp_lane.FleetUrlRefused) as excinfo:
            cdp_lane.open_cdp_tab_target(9222, url)
        http_json.assert_not_called()
    msg = str(excinfo.value)
    assert "/secret" not in msg
    assert "token=abc" not in msg
