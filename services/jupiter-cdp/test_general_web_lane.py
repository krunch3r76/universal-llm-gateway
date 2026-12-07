"""Offline checks for the general-web Jupiter CDP lane and web-fetcher wiring."""

from __future__ import annotations

import re
import tomllib
from pathlib import Path

import pytest

pytestmark = pytest.mark.offline

_REPO = Path(__file__).resolve().parents[2]
_PINS = _REPO / "services" / "jupiter-cdp" / "pins.toml"
_TARGET = _REPO / "services" / "jupiter-cdp" / "jupiter-cdp.target"
_WEB_FETCHER = _REPO / "services" / "jupiter-cdp" / "web-fetcher.service"
_INSTALL_SH = _REPO / "services" / "jupiter-cdp" / "install.sh"
_GENERAL_WEB_UNIT = "cdp-lane@general-web.service"
_FLEET_UNIT = "cdp-lane@fleet.service"


def _general_web_port() -> int:
    with _PINS.open("rb") as handle:
        lanes = tomllib.load(handle)["lanes"]
    return int(lanes["general-web"]["port"])


def _general_web_cdp_url() -> str:
    return f"http://127.0.0.1:{_general_web_port()}"


def test_jupiter_cdp_target_lists_general_web_lane() -> None:
    text = _TARGET.read_text()
    for key in ("Wants=", "Upholds=", "After="):
        line = next(ln for ln in text.splitlines() if ln.startswith(key))
        assert _GENERAL_WEB_UNIT in line, key


def test_web_fetcher_depends_on_general_web_not_fleet() -> None:
    text = _WEB_FETCHER.read_text()
    assert f"After={_GENERAL_WEB_UNIT}" in text
    assert f"Requires={_GENERAL_WEB_UNIT}" in text
    assert _FLEET_UNIT not in text


def test_web_fetcher_cdp_url_matches_install_wrapper() -> None:
    expected = _general_web_cdp_url()
    web_fetcher_text = _WEB_FETCHER.read_text()
    web_fetcher_lines = web_fetcher_text.splitlines()
    assert web_fetcher_lines, "expected web-fetcher-related lines"
    assert "9222" not in "".join(web_fetcher_lines)

    install = _INSTALL_SH.read_text()
    wrapper_lines = [
        ln
        for ln in install.splitlines()
        if "jupiter-web-fetcher" in ln or "--cdp-url" in ln
    ]
    assert wrapper_lines, "expected jupiter-web-fetcher wrapper lines"
    assert "9222" not in "".join(wrapper_lines)

    env_line = next(
        ln
        for ln in web_fetcher_text.splitlines()
        if ln.startswith("Environment=BROWSER_CDP_URL=")
    )
    env_url = env_line.removeprefix("Environment=BROWSER_CDP_URL=")
    assert env_url == expected

    match = re.search(r"--cdp-url\s+(http://127\.0\.0\.1:\d+)", install)
    assert match is not None
    assert match.group(1) == expected


def test_general_web_profile_distinct_from_other_lanes() -> None:
    with _PINS.open("rb") as handle:
        lanes = tomllib.load(handle)["lanes"]
    general_profile = lanes["general-web"]["profile"]
    others = {lanes[name]["profile"] for name in lanes if name != "general-web"}
    assert general_profile not in others
