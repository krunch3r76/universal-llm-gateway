"""R3 §2b process/restart ownership tests (Fable verdict oracles)."""

from __future__ import annotations

import json
import os
import signal
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[3]
_LIBS = _REPO_ROOT / "libs"
_WEB_FETCHER_SCRIPT = _REPO_ROOT / "scripts" / "web-fetcher"
_PYTHON = os.environ.get("PYTHON", sys.executable)

_BLOCKED_CDP = (
    list(range(9222, 9292)) + list(range(9338, 9346)) + list(range(9400, 9420))
)


def _free_port() -> int:
    for _ in range(200):
        port = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        port.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            port.bind(("127.0.0.1", 0))
            n = port.getsockname()[1]
        finally:
            port.close()
        if n not in _BLOCKED_CDP:
            return n
    raise RuntimeError("no free port")


def _wait_http(url: str, timeout: float = 30.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            with urllib.request.urlopen(url, timeout=2) as resp:
                if resp.status == 200:
                    return
        except (urllib.error.URLError, TimeoutError):
            time.sleep(0.15)
    raise TimeoutError(f"HTTP not ready: {url}")


def _json_post(
    url: str, body: dict[str, Any], timeout: float = 120.0
) -> dict[str, Any]:
    req = urllib.request.Request(
        url,
        data=json.dumps(body).encode(),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode())


def _page_targets(cdp_port: int) -> dict[str, str]:
    with urllib.request.urlopen(
        f"http://127.0.0.1:{cdp_port}/json/list", timeout=5
    ) as resp:
        data = json.loads(resp.read().decode())
    return {
        t["id"]: t.get("url", "")
        for t in data
        if t.get("type") == "page" and t.get("id")
    }


def _open_cdp_page(cdp_port: int, url: str) -> str:
    encoded = urllib.request.quote(url, safe="")
    req = urllib.request.Request(
        f"http://127.0.0.1:{cdp_port}/json/new?{encoded}",
        method="PUT",
    )
    with urllib.request.urlopen(req, timeout=10) as resp:
        created = json.loads(resp.read().decode())
    return str(created["id"])


class _StallState:
    arrived = threading.Event()
    release = threading.Event()


def _second_loopback_host() -> str:
    probe = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        probe.bind(("127.0.0.2", 0))
        return "127.0.0.2"
    except OSError:
        return "127.0.0.1"
    finally:
        probe.close()


def _make_http_server(port: int, *, host: str = "127.0.0.1") -> ThreadingHTTPServer:
    stall = _StallState()

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            if self.path.startswith("/stall"):
                stall.arrived.set()
                stall.release.wait(timeout=120)
                self.send_response(200)
                self.send_header("Content-Type", "text/html")
                self.end_headers()
                self.wfile.write(b"<html><body>stall</body></html>")
                return
            path = self.path.split("?", 1)[0]
            if path in ("/", "/operator", "/a", "/b", "/c"):
                self.send_response(200)
                self.send_header("Content-Type", "text/html")
                self.end_headers()
                body = f"<html><head><title>{path}</title></head><body>{path}</body></html>"
                self.wfile.write(body.encode())
                return
            self.send_response(404)
            self.end_headers()

        def log_message(self, *_args: Any) -> None:
            return

    srv = ThreadingHTTPServer((host, port), Handler)
    srv.stall_state = stall  # type: ignore[attr-defined]
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    return srv


def _chrome_executable() -> str:
    try:
        from playwright.sync_api import sync_playwright

        with sync_playwright() as p:
            return str(p.chromium.executable_path)
    except Exception:
        pass
    for candidate in ("chromium", "chromium-browser", "google-chrome-stable"):
        try:
            return subprocess.check_output(["which", candidate], text=True).strip()
        except subprocess.CalledProcessError:
            continue
    pytest.skip("Playwright Chromium or system chromium not available")


def _launch_chromium(cdp_port: int, user_data: Path) -> subprocess.Popen[bytes]:
    chrome = _chrome_executable()
    return subprocess.Popen(
        [
            chrome,
            f"--remote-debugging-port={cdp_port}",
            f"--user-data-dir={user_data}",
            "--headless=new",
            "--no-first-run",
            "--no-default-browser-check",
            "--disable-gpu",
            "about:blank",
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )


def _start_web_fetcher(
    fetch_port: int,
    cdp_url: str,
    *,
    attached_close: str = "1",
    extra_env: dict[str, str] | None = None,
) -> subprocess.Popen[bytes]:
    env = os.environ.copy()
    env.update(
        {
            "PYTHONPATH": os.pathsep.join(
                [str(_LIBS), str(_REPO_ROOT / "services" / "universal-stargate")]
            ),
            "BROWSER_CDP_URL": cdp_url,
            "WEB_FETCHER_ATTACHED_CLOSE": attached_close,
            "WEB_FETCHER_R3_TEST_HOOKS": "1",
        }
    )
    if extra_env:
        env.update(extra_env)
    proc = subprocess.Popen(
        [
            _PYTHON,
            str(_WEB_FETCHER_SCRIPT),
            "--port",
            str(fetch_port),
            "--cdp-url",
            cdp_url,
        ],
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        start_new_session=True,
    )
    _wait_http(f"http://127.0.0.1:{fetch_port}/health")
    return proc


def _pids_in_pgid(pgid: int) -> list[int]:
    result = subprocess.run(
        ["ps", "-o", "pid=", "-g", str(pgid)],
        capture_output=True,
        text=True,
        check=False,
    )
    return [int(line) for line in result.stdout.split() if line.strip().isdigit()]


def _stop_process_group(
    proc: subprocess.Popen[bytes], sig: int = signal.SIGKILL
) -> None:
    """Signal the child's process group and wait for exit.

    Jupiter ``web-fetcher.service`` sets ``TimeoutStopUSec=90``. SIGTERM sends
    wait up to 90s before SIGKILL escalation; callers need not wait the full
    budget when the child exits sooner. Abrupt SIGKILL uses a 30s reap wait only.
    """
    try:
        os.killpg(proc.pid, sig)
    except ProcessLookupError:
        return
    wait_s = 90.0 if sig == signal.SIGTERM else 30.0
    try:
        proc.wait(timeout=wait_s)
    except subprocess.TimeoutExpired:
        if sig != signal.SIGKILL:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                return
        proc.wait(timeout=10)


@pytest.fixture(scope="module")
def playwright_chromium() -> None:
    try:
        import playwright  # noqa: F401
    except ImportError:
        pytest.skip("playwright not installed")
    try:
        subprocess.run(
            [_PYTHON, "-m", "playwright", "install", "chromium"],
            check=False,
            capture_output=True,
            timeout=300,
        )
    except (subprocess.TimeoutExpired, OSError):
        pytest.skip("playwright chromium install failed")


@pytest.fixture
def r3_fixture(playwright_chromium: None, tmp_path: Path) -> dict[str, Any]:
    http_port = _free_port()
    cdp_port = _free_port()
    fetch_port = _free_port()
    http_srv = _make_http_server(http_port)
    http_base = f"http://127.0.0.1:{http_port}"
    cdp_url = f"http://127.0.0.1:{cdp_port}"
    profile = tmp_path / "chrome-profile"
    profile.mkdir()
    chrome = _launch_chromium(cdp_port, profile)
    try:
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            try:
                _page_targets(cdp_port)
                break
            except urllib.error.URLError:
                time.sleep(0.2)
        else:
            raise RuntimeError("chromium CDP not ready")

        foreign_id = _open_cdp_page(cdp_port, f"{http_base}/operator")
        yield {
            "http_port": http_port,
            "http_base": http_base,
            "cdp_port": cdp_port,
            "cdp_url": cdp_url,
            "fetch_port": fetch_port,
            "foreign_id": foreign_id,
            "http_srv": http_srv,
        }
    finally:
        http_srv.shutdown()
        try:
            os.killpg(chrome.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        chrome.wait(timeout=10)


def _p_set(cdp_port: int) -> set[str]:
    return set(_page_targets(cdp_port).keys())


def _url_of(cdp_port: int, target_id: str) -> str:
    return _page_targets(cdp_port).get(target_id, "")


@pytest.mark.parametrize("case", ["session_retained", "default_in_flight"])
def test_web_fetcher_abrupt_loss_resets_map_prior_targets_foreign(
    r3_fixture: dict[str, Any], case: str
) -> None:
    """Abrupt child loss resets the map; foreign/orphan targets survive (no reclamation)."""
    cdp_port = r3_fixture["cdp_port"]
    fetch_port = r3_fixture["fetch_port"]
    http_base = r3_fixture["http_base"]
    foreign_id = r3_fixture["foreign_id"]
    http_srv: ThreadingHTTPServer = r3_fixture["http_srv"]
    stall: _StallState = http_srv.stall_state  # type: ignore[attr-defined]

    child_a = _start_web_fetcher(fetch_port, r3_fixture["cdp_url"])
    s0 = _p_set(cdp_port)
    assert foreign_id in s0

    stall.release.clear()
    stall.arrived.clear()

    if case == "session_retained":
        _json_post(
            f"http://127.0.0.1:{fetch_port}/_r3/fetch",
            {
                "url": f"{http_base}/a",
                "reuse_tab": True,
                "session_key": "k",
                "raw": True,
            },
        )
        s1 = _p_set(cdp_port)
        assert len(s1 - s0) == 1
        o1 = next(iter(s1 - s0))
        assert _url_of(cdp_port, o1).rstrip("/").endswith("/a")
    else:
        stall.arrived.clear()
        thread = threading.Thread(
            target=lambda: _json_post(
                f"http://127.0.0.1:{fetch_port}/_r3/fetch",
                {"url": f"{http_base}/stall", "raw": True},
                timeout=180,
            ),
            daemon=True,
        )
        thread.start()
        if not stall.arrived.wait(timeout=30):
            raise AssertionError("stall handler not reached")
        s1 = _p_set(cdp_port)
        assert len(s1 - s0) == 1
        o1 = next(iter(s1 - s0))

    assert o1 in _p_set(cdp_port)
    child_a_pgid = child_a.pid
    _stop_process_group(child_a, signal.SIGKILL)
    assert _pids_in_pgid(child_a_pgid) == []
    stall.release.set()
    if case == "default_in_flight":
        thread.join(timeout=10)

    s2 = _p_set(cdp_port)
    assert s2 == s1
    assert _url_of(cdp_port, foreign_id).rstrip("/").endswith("/operator")
    if case == "session_retained":
        assert _url_of(cdp_port, o1).rstrip("/").endswith("/a")

    child_b = _start_web_fetcher(fetch_port, r3_fixture["cdp_url"])
    map_info = json.loads(
        urllib.request.urlopen(
            f"http://127.0.0.1:{fetch_port}/_r3/map", timeout=5
        ).read()
    )
    assert map_info["session_map_size"] == 0
    assert _p_set(cdp_port) == s1

    lc = json.loads(
        urllib.request.urlopen(
            f"http://127.0.0.1:{fetch_port}/_r3/map", timeout=5
        ).read()
    )
    _json_post(
        f"http://127.0.0.1:{fetch_port}/_r3/fetch",
        {"url": f"{http_base}/b", "raw": True},
    )
    after_lc = json.loads(
        urllib.request.urlopen(
            f"http://127.0.0.1:{fetch_port}/_r3/map", timeout=5
        ).read()
    )
    created = set(after_lc.get("call_created", [])) - set(lc.get("call_created", []))
    destroyed = set(after_lc.get("call_destroyed", [])) - set(
        lc.get("call_destroyed", [])
    )
    assert len(created) == 1
    n1 = next(iter(created))
    assert created == {n1}
    assert destroyed == {n1}
    assert n1 not in s1

    s3 = _p_set(cdp_port)
    assert s3 == s1
    assert o1 in s3
    assert _url_of(cdp_port, foreign_id).rstrip("/").endswith("/operator")
    if case == "session_retained":
        assert _url_of(cdp_port, o1).rstrip("/").endswith("/a")
    assert len(s3) == len(s0) + 1

    _stop_process_group(child_b)


def test_web_fetcher_graceful_shutdown_closes_owned_not_foreign(
    r3_fixture: dict[str, Any], tmp_path: Path
) -> None:
    """SIGTERM drain closes owned session pages; foreign pages stay open."""
    cdp_port = r3_fixture["cdp_port"]
    host2 = _second_loopback_host()
    http_port2 = _free_port()
    http_srv2 = _make_http_server(http_port2, host=host2)
    http_base1 = r3_fixture["http_base"]
    http_base2 = f"http://{host2}:{http_port2}"
    fetch_port = _free_port()

    foreign1 = r3_fixture["foreign_id"]
    foreign2 = _open_cdp_page(cdp_port, f"{http_base2}/operator")
    if host2 == "127.0.0.1":
        pytest.skip("no distinct loopback alias for second host")
    child = _start_web_fetcher(fetch_port, r3_fixture["cdp_url"])
    s0 = _p_set(cdp_port)
    assert foreign1 in s0 and foreign2 in s0

    _json_post(
        f"http://127.0.0.1:{fetch_port}/_r3/fetch",
        {
            "url": f"{http_base1}/a",
            "reuse_tab": True,
            "session_key": "k1",
            "raw": True,
        },
    )
    mid = _p_set(cdp_port)
    o1 = next(iter(mid - s0))
    _json_post(
        f"http://127.0.0.1:{fetch_port}/_r3/fetch",
        {
            "url": f"{http_base2}/a",
            "reuse_tab": True,
            "session_key": "k2",
            "raw": True,
        },
    )
    after_fetch = _p_set(cdp_port)
    o2 = next(iter(after_fetch - mid))
    assert after_fetch == s0 | {o1, o2}

    stop_deadline = time.monotonic() + 90.0
    _stop_process_group(child, signal.SIGTERM)
    while time.monotonic() < stop_deadline:
        if child.poll() is not None:
            break
        time.sleep(0.2)
    assert child.poll() is not None, "child did not exit within Jupiter stop budget"
    assert child.returncode in (
        0,
        -signal.SIGTERM,
    ), f"expected clean stop exit after drain, got {child.returncode}"

    s2 = _p_set(cdp_port)
    assert s2 == s0
    assert _url_of(cdp_port, foreign1).rstrip("/").endswith("/operator")
    assert _url_of(cdp_port, foreign2).rstrip("/").endswith("/operator")
    http_srv2.shutdown()


def test_web_fetcher_post_restart_reuse_tab_does_not_bind_orphan(
    r3_fixture: dict[str, Any],
) -> None:
    """Post-restart reuse_tab with stale key creates a new target; orphan untouched."""
    cdp_port = r3_fixture["cdp_port"]
    fetch_port = r3_fixture["fetch_port"]
    http_base = r3_fixture["http_base"]
    foreign_id = r3_fixture["foreign_id"]

    child_a = _start_web_fetcher(fetch_port, r3_fixture["cdp_url"])
    s0 = _p_set(cdp_port)
    _json_post(
        f"http://127.0.0.1:{fetch_port}/_r3/fetch",
        {
            "url": f"{http_base}/a",
            "reuse_tab": True,
            "session_key": "k",
            "raw": True,
        },
    )
    s1 = _p_set(cdp_port)
    o1 = next(iter(s1 - s0))
    _stop_process_group(child_a, signal.SIGKILL)

    child_b = _start_web_fetcher(fetch_port, r3_fixture["cdp_url"])
    map0 = json.loads(
        urllib.request.urlopen(
            f"http://127.0.0.1:{fetch_port}/_r3/map", timeout=5
        ).read()
    )
    assert map0["session_map_size"] == 0
    assert _p_set(cdp_port) == s1

    _json_post(
        f"http://127.0.0.1:{fetch_port}/_r3/fetch",
        {
            "url": f"{http_base}/c",
            "reuse_tab": True,
            "session_key": "k",
            "raw": True,
        },
    )
    s4 = _p_set(cdp_port)
    s1_set = s1
    new_ids = s4 - s1_set
    assert len(new_ids) == 1
    s1_id = next(iter(new_ids))
    assert _url_of(cdp_port, s1_id).rstrip("/").endswith("/c")
    assert _url_of(cdp_port, o1).rstrip("/").endswith("/a")
    assert _url_of(cdp_port, foreign_id).rstrip("/").endswith("/operator")

    _json_post(
        f"http://127.0.0.1:{fetch_port}/_r3/fetch",
        {
            "url": f"{http_base}/b",
            "reuse_tab": True,
            "session_key": "k",
            "raw": True,
        },
    )
    assert _p_set(cdp_port) == s4
    assert _url_of(cdp_port, s1_id).rstrip("/").endswith("/b")
    assert _url_of(cdp_port, o1).rstrip("/").endswith("/a")

    _json_post(
        f"http://127.0.0.1:{fetch_port}/_r3/close_session",
        {"session_key": "k"},
    )
    assert _p_set(cdp_port) == s1
    assert o1 in _p_set(cdp_port)
    assert len(_p_set(cdp_port)) == len(s0) + 1

    _stop_process_group(child_b)


def test_attached_close_env_off_map_inert_drain_closes_zero(
    r3_fixture: dict[str, Any],
) -> None:
    """A1: with ATTACHED_CLOSE=0, maps stay empty and SIGTERM drain closes no pages."""
    cdp_port = r3_fixture["cdp_port"]
    fetch_port = r3_fixture["fetch_port"]
    http_base = r3_fixture["http_base"]

    child = _start_web_fetcher(fetch_port, r3_fixture["cdp_url"], attached_close="0")
    _json_post(
        f"http://127.0.0.1:{fetch_port}/_r3/fetch",
        {
            "url": f"{http_base}/a",
            "reuse_tab": True,
            "session_key": "k",
            "raw": True,
        },
    )
    map_after = json.loads(
        urllib.request.urlopen(
            f"http://127.0.0.1:{fetch_port}/_r3/map", timeout=5
        ).read()
    )
    assert map_after["ownership_map_size"] == 0
    assert map_after["session_map_size"] == 0
    assert not map_after.get("call_created")

    before_term = _p_set(cdp_port)

    _stop_process_group(child, signal.SIGTERM)
    deadline = time.monotonic() + 95
    while time.monotonic() < deadline:
        if child.poll() is not None:
            break
        time.sleep(0.2)

    assert _p_set(cdp_port) == before_term
    assert r3_fixture["foreign_id"] in before_term


def test_attached_close_in_flight_drain_skips_locked_owned(
    r3_fixture: dict[str, Any],
) -> None:
    """A2: in-flight owned fetch holds lock; SIGTERM drain skips without closing."""
    cdp_port = r3_fixture["cdp_port"]
    fetch_port = r3_fixture["fetch_port"]
    http_base = r3_fixture["http_base"]
    http_srv: ThreadingHTTPServer = r3_fixture["http_srv"]
    stall: _StallState = http_srv.stall_state  # type: ignore[attr-defined]

    s0 = _p_set(cdp_port)
    child = _start_web_fetcher(fetch_port, r3_fixture["cdp_url"], attached_close="1")
    stall.release.clear()
    stall.arrived.clear()
    thread = threading.Thread(
        target=lambda: _json_post(
            f"http://127.0.0.1:{fetch_port}/_r3/fetch",
            {"url": f"{http_base}/stall", "raw": True},
            timeout=180,
        ),
        daemon=True,
    )
    thread.start()
    if not stall.arrived.wait(timeout=30):
        raise AssertionError("stall handler not reached")
    s1 = _p_set(cdp_port)
    o1 = next(iter(s1 - s0))
    map_info = json.loads(
        urllib.request.urlopen(
            f"http://127.0.0.1:{fetch_port}/_r3/map", timeout=5
        ).read()
    )
    assert map_info["ownership_map_size"] >= 1
    assert o1 in map_info.get("call_created", [])

    _stop_process_group(child, signal.SIGTERM)
    deadline = time.monotonic() + 95
    while time.monotonic() < deadline:
        if child.poll() is not None:
            break
        time.sleep(0.2)

    assert o1 in _p_set(cdp_port)
    assert _url_of(cdp_port, o1).startswith("http")

    stall.release.set()
    thread.join(timeout=10)


@pytest.fixture
def r3_child(r3_fixture: dict[str, Any]) -> dict[str, Any]:
    """One web-fetcher child with attached close enabled."""
    fetch_port = _free_port()
    child = _start_web_fetcher(fetch_port, r3_fixture["cdp_url"], attached_close="1")
    try:
        yield {
            **r3_fixture,
            "fetch_port": fetch_port,
            "child": child,
            "fetch_base": f"http://127.0.0.1:{fetch_port}",
        }
    finally:
        _stop_process_group(child)


def test_attached_fetch_closes_created_page(r3_child: dict[str, Any]) -> None:
    """Attached default: created page closed after return (count = baseline)."""
    cdp_port = r3_child["cdp_port"]
    http_base = r3_child["http_base"]
    fetch_base = r3_child["fetch_base"]
    baseline = _p_set(cdp_port)
    _json_post(f"{fetch_base}/_r3/fetch", {"url": f"{http_base}/a", "raw": True})
    assert _p_set(cdp_port) == baseline


def test_attached_fetch_closes_page_on_navigation_error(
    r3_child: dict[str, Any],
) -> None:
    """Navigation failure still closes owned page (count = baseline)."""
    cdp_port = r3_child["cdp_port"]
    fetch_base = r3_child["fetch_base"]
    bad_port = _free_port()
    baseline = _p_set(cdp_port)
    # Hold port closed — no listener.
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        sock.bind(("127.0.0.1", bad_port))
    except OSError:
        bad_port = _free_port()
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.bind(("127.0.0.1", bad_port))
    try:
        out = _json_post(
            f"{fetch_base}/_r3/fetch",
            {"url": f"http://127.0.0.1:{bad_port}/nope", "raw": True},
        )
        assert "error" in out
        assert _p_set(cdp_port) == baseline
    finally:
        sock.close()


def test_attached_fetch_does_not_navigate_foreign_same_host_page(
    r3_child: dict[str, Any],
) -> None:
    """Foreign same-host operator page URL unchanged after attached fetch."""
    cdp_port = r3_child["cdp_port"]
    http_base = r3_child["http_base"]
    fetch_base = r3_child["fetch_base"]
    foreign_id = r3_child["foreign_id"]
    before = _url_of(cdp_port, foreign_id)
    _json_post(f"{fetch_base}/_r3/fetch", {"url": f"{http_base}/b", "raw": True})
    assert _url_of(cdp_port, foreign_id) == before


def test_attached_fetch_20x_page_count_returns_to_baseline(
    r3_child: dict[str, Any],
) -> None:
    """Twenty fetches across three hosts restore page count to baseline."""
    cdp_port = r3_child["cdp_port"]
    http_base = r3_child["http_base"]
    fetch_base = r3_child["fetch_base"]
    baseline = _p_set(cdp_port)
    paths = ("/a", "/b", "/c")
    for i in range(20):
        path = paths[i % 3]
        _json_post(
            f"{fetch_base}/_r3/fetch",
            {"url": f"{http_base}{path}", "raw": True},
        )
    assert _p_set(cdp_port) == baseline


def test_reuse_tab_session_key_same_target_then_ttl_close(
    r3_child: dict[str, Any],
) -> None:
    """Reuse under session_key; idle past TTL evicted on next call (not close_session)."""
    from web_fetcher import owned_targets

    assert owned_targets.session_ttl_seconds() == 900.0

    cdp_port = r3_child["cdp_port"]
    http_base = r3_child["http_base"]
    fetch_port = _free_port()
    ttl_s = "2"
    child = _start_web_fetcher(
        fetch_port,
        r3_child["cdp_url"],
        attached_close="1",
        extra_env={"WEB_FETCHER_SESSION_TTL_S": ttl_s},
    )
    fetch_base = f"http://127.0.0.1:{fetch_port}"
    try:
        baseline = _p_set(cdp_port)
        body = {
            "url": f"{http_base}/a",
            "reuse_tab": True,
            "session_key": "ttl-k",
            "raw": True,
        }
        _json_post(f"{fetch_base}/_r3/fetch", body)
        after_first = _p_set(cdp_port)
        assert len(after_first - baseline) == 1
        owned = next(iter(after_first - baseline))

        _json_post(f"{fetch_base}/_r3/fetch", body)
        assert owned in _p_set(cdp_port)
        assert _url_of(cdp_port, owned).rstrip("/").endswith("/a")

        time.sleep(float(ttl_s) + 0.5)
        _json_post(f"{fetch_base}/_r3/fetch", body)
        assert _p_set(cdp_port) == baseline
    finally:
        _stop_process_group(child)


def test_attached_close_env_off_restores_base(r3_fixture: dict[str, Any]) -> None:
    """WEB_FETCHER_ATTACHED_CLOSE=0: same-host reuse, pages not closed between calls."""
    cdp_port = r3_fixture["cdp_port"]
    http_base = r3_fixture["http_base"]
    fetch_port = _free_port()
    child = _start_web_fetcher(fetch_port, r3_fixture["cdp_url"], attached_close="0")
    fetch_base = f"http://127.0.0.1:{fetch_port}"
    try:
        baseline = _p_set(cdp_port)
        url = f"{http_base}/a"
        _json_post(f"{fetch_base}/_r3/fetch", {"url": url, "raw": True})
        mid = _p_set(cdp_port)
        assert mid == baseline, "same-host reuse must not open a new page"
        on_a = [
            tid
            for tid in mid
            if _url_of(cdp_port, tid).rstrip("/").endswith("/a")
        ]
        assert len(on_a) == 1
        reused = on_a[0]
        _json_post(f"{fetch_base}/_r3/fetch", {"url": url, "raw": True})
        after = _p_set(cdp_port)
        assert after == mid
        assert _url_of(cdp_port, reused).rstrip("/").endswith("/a")
    finally:
        _stop_process_group(child)
