"""Profile-keyed CDP browser-lane allocator for Jupiter Chrome.

Runs ON Jupiter (where the locks, profiles and Chrome live). A *lane* is a
``(profile, port)`` pair; the scarce, identity-bearing resource is the
**profile** (Chrome's ProcessSingleton admits one process per
``--user-data-dir``, and the cookie lineage is the anti-abuse surface), so the
lease keys on the profile suffix and the port is fungible metadata.

Lane states (Fable adjudication, thread 4917):
  active   — the profile flock is held by a live process (never reuse/kill)
  dangling — Chrome listening but no flock held (reuse-warm)
  free     — nothing listening

Fleet URL policy (``pins.toml`` ``[url_policy.*]``): ``open_cdp_tab_target`` refuses
non-allowed pages on pinned fleet port :9222 before any CDP HTTP call.

Enforcement invariants (each proven by a kernel experiment in the consult):
  * fcntl.flock only (never lockf / POSIX record locks — they do not interlock)
  * lockfiles are PERMANENT — never unlinked (rm -> new inode -> double-hold)
  * O_CLOEXEC on the lock fd so a detached Chrome never inherits the lease
  * Chrome (the resource) is detached and survives as a warm dangling lane;
    nothing that speaks CDP is ever detached — drivers die with the holder
  * acquisition is one process: alloc.lock -> (fresh: NB-claim suffix+profile
    flock, retry next -N) OR (canonical: profile flock queue OUTSIDE alloc.lock)
    -> attest/launch under alloc.lock -> write metadata -> drop alloc.lock ->
    run -> exit (releases the profile flock)

Events are advisory over this flock SOT; a crashed holder emits no release, so
consumers treat a missing release as UNKNOWN and re-probe ground truth.
"""

from __future__ import annotations

import contextlib
import contextvars
import fcntl
import json
import os
import shutil
import signal
import socket
import subprocess
import time
import tomllib
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

from claude_bundles.cdp_cookie_seed import CookieSeedError, seed_lane_cookies

LANE_DIR = Path.home() / ".gateway" / "cdp-lanes"
ALLOC_LOCK = LANE_DIR / "alloc.lock"
PRIMARY_PROFILE = Path.home() / ".gateway" / "claude-ai-chrome-profile"

# 9222 is pinned outside the pool: the attended operator seat + web-fetcher are
# standing multi-consumers there, deliberately out of contract.
PORT_RANGE = range(9223, 9240)

# intent -> canonical profile suffix. --fresh mints "<suffix>-2", "-3", ...
INTENT_SUFFIX = {
    "ask": "ask",
    "fable": "fable-consult",
    "opus": "opus-consult",
}

_CHROME_BIN = "google-chrome"
_LAUNCH_WAIT_S = 20
_POLL_MS = 250
# Jupiter standing default is Xvfb :2 (jupiter-cdp-xvfb@2.service).
# Xwayland :1 remains for legacy/attended cosmic-comp glances; MaxClients is per-server.
_DEFAULT_DISPLAY = ":2"
# Inherited DISPLAY=:1 (cosmic/Xwayland unit env) maps to the CDP Xvfb seat (:2).
_INHERITED_DISPLAY_REMAP = {":1": ":2"}


def _display_digit(display: str) -> str:
    """Strip leading colon from an X display name (``:2`` → ``2``)."""
    d = display.strip()
    if d.startswith(":"):
        return d[1:]
    return d


def xauthority_for_display(display: str) -> Path:
    """Per-display Xauthority path written by ``jupiter-cdp-xvfb@.service``.

    Prefer ``resolve_display_auth`` / ``chrome_display_env`` for mint — this
    helper only names the *convention* path (may be absent while flat auth works).
    """
    from claude_bundles.cdp_display_auth import per_display_auth_path

    return per_display_auth_path(display)


def _display_key(display: str) -> str:
    text = display.strip()
    if not text.startswith(":"):
        text = f":{text}"
    return text.split(".", 1)[0]


def cdp_display(display: str | None = None) -> str:
    """X display for CDP Chrome (explicit *display* > ``CDP_DISPLAY`` > ``DISPLAY`` > ``:2``).

    When only ``DISPLAY`` is set, ``:1`` remaps to ``:2`` so CDP mint uses the Xvfb seat
    while the cdp-ask unit may inherit cosmic's ``DISPLAY=:1``.
    """
    if display is not None:
        val = display.strip()
        if val:
            return val
    cdp_val = os.environ.get("CDP_DISPLAY", "").strip()
    if cdp_val:
        key = _display_key(cdp_val)
        return _INHERITED_DISPLAY_REMAP.get(key, key)
    inherited = os.environ.get("DISPLAY", "").strip()
    if inherited:
        key = _display_key(inherited)
        return _INHERITED_DISPLAY_REMAP.get(key, key)
    return _DEFAULT_DISPLAY


def cdp_display_for_account(account_id: str | None) -> str:
    """X display for CDP Chrome for *account_id* (default uses ``cdp_display()``)."""
    from claude_bundles.cdp_registry.models import (
        DEFAULT_ACCOUNT_ID,
        account_display,
        normalize_account_id,
        validate_default_display_resolved,
    )

    norm = normalize_account_id(account_id)
    if norm == DEFAULT_ACCOUNT_ID:
        resolved = cdp_display()
        validate_default_display_resolved(resolved)
        return resolved
    return account_display(norm)


def cdp_display_candidates(account_id: str | None = None) -> list[str]:
    """Single mint display for *account_id* (no cross-display fallover)."""
    return [cdp_display_for_account(account_id)]


# Admitted display for a 2-arg ``_launch_chrome`` call. Optional argument wins.
_LAUNCH_DISPLAY: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "cdp_launch_display", default=None
)


@contextlib.contextmanager
def launch_display(display: str | None) -> Iterator[None]:
    """Bind the display ``_launch_chrome`` uses when its argument is omitted."""
    token = _LAUNCH_DISPLAY.set(display)
    try:
        yield
    finally:
        _LAUNCH_DISPLAY.reset(token)


_LAUNCH_ACCOUNT: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "cdp_launch_account", default=None
)


@contextlib.contextmanager
def launch_account(account_id: str | None) -> Iterator[None]:
    """Bind the account ``_launch_chrome`` uses when its argument is omitted."""
    token = _LAUNCH_ACCOUNT.set(account_id)
    try:
        yield
    finally:
        _LAUNCH_ACCOUNT.reset(token)


def resolve_effective_account_id(
    account_id: str | None = None, profile: Path | None = None
) -> str:
    """Effective account for profile seed and cookie transfer."""
    from claude_bundles.cdp_registry.models import normalize_account_id

    explicit = str(account_id or "").strip()
    if explicit:
        return normalize_account_id(explicit)
    ctx = _LAUNCH_ACCOUNT.get()
    if ctx is not None and str(ctx).strip():
        return normalize_account_id(str(ctx))
    if profile is not None:
        prefix = f"{PRIMARY_PROFILE.name}-account-"
        if profile.name.startswith(prefix):
            return normalize_account_id(
                profile.name.removeprefix(f"{PRIMARY_PROFILE.name}-")
            )
    return "default"


def chrome_display_env(display: str | None = None) -> dict[str, str]:
    """Env for headed CDP Chrome: resolved XAUTHORITY, never parent fallthrough.

    Clears inherited ``XAUTHORITY`` then sets the cookie from
    ``resolve_display_auth`` (per-display → flat → live Xvfb ``-auth``). Pins
    ``LC_ALL=C`` so listen-timeout log tokens stay English (Opus F6).

    Drops ``WAYLAND_DISPLAY`` / ``XDG_SESSION_TYPE``: with them inherited from
    the cdp-ask unit, Chrome auto-selected the Wayland backend and every seat
    became a client of the desktop compositor, dying together on each output
    reconfiguration (a:36969, seven kill batches on 2026-09-29). Paired with
    ``--ozone-platform=x11`` in ``chrome_launch_argv``.
    """
    from claude_bundles.cdp_display_auth import apply_display_auth_env

    display_val = cdp_display(display)
    env = dict(os.environ)
    env.pop("WAYLAND_DISPLAY", None)
    env.pop("XDG_SESSION_TYPE", None)
    apply_display_auth_env(env, display_val)
    env.setdefault("LC_ALL", "C")
    env.setdefault("LANG", "C")
    return env


class LaneError(RuntimeError):
    """Base for lane-allocation failures."""


class SignalChildRefusedError(OSError):
    """Refused to signal a process group this lane did not launch."""


class LaneBusyError(LaneError):
    """The requested profile is actively leased and the queue timed out."""


@dataclass(frozen=True)
class FleetUrlPolicy:
    """Per-port URL allowance loaded from ``pins.toml`` ``[url_policy.<lane>]``."""

    lane: str
    port: int
    allowed_hosts: tuple[str, ...]
    refer_lane: str
    refer_cdp_url: str


class FleetUrlRefused(LaneError):  # noqa: N818 — spec-named refusal type
    """Tab URL is not allowed on a lane guarded by ``[url_policy.*]``."""

    def __init__(
        self,
        *,
        port: int,
        lane: str,
        host: str,
        refer_lane: str,
        refer_cdp_url: str,
    ) -> None:
        self.port = port
        self.lane = lane
        self.host = host
        self.refer_lane = refer_lane
        self.refer_cdp_url = refer_cdp_url
        super().__init__(
            f"port {port} (lane {lane}) opens claude.ai pages only; "
            f"open {host} on lane {refer_lane} at {refer_cdp_url}"
        )


def _ulg_pins_path() -> Path | None:
    repo = os.environ.get("ULG_REPO", "").strip()
    if not repo:
        return None
    return Path(repo) / "services" / "jupiter-cdp" / "pins.toml"


def builtin_fleet_url_policy() -> FleetUrlPolicy:
    """Built-in fleet URL policy when ``pins.toml`` is missing or invalid."""
    return FleetUrlPolicy(
        lane="fleet",
        port=9222,
        allowed_hosts=("claude.ai",),
        refer_lane="general-web",
        refer_cdp_url="http://127.0.0.1:9360",
    )


def _host_matches_allowed(hostname: str, allowed_host: str) -> bool:
    host = hostname.lower().rstrip(".")
    allowed = allowed_host.lower().rstrip(".")
    return host == allowed or host.endswith(f".{allowed}")


def _url_has_forbidden_chars(url: str) -> bool:
    for ch in url:
        if ch == "\\" or ord(ch) <= 0x20 or ord(ch) == 0x7F:
            return True
    return False


def _refusal_host(url: str) -> str:
    try:
        parts = urlsplit(url)
        if parts.hostname:
            return parts.hostname.lower().rstrip(".")
        if parts.scheme:
            return parts.scheme
    except ValueError:
        pass
    return url or ""


def fleet_url_permitted(url: str, allowed_hosts: tuple[str, ...]) -> bool:
    """Return whether *url* may open on a lane with *allowed_hosts*."""
    if url == "about:blank":
        return True
    if _url_has_forbidden_chars(url):
        return False
    try:
        parts = urlsplit(url)
    except ValueError:
        return False
    if parts.scheme != "https":
        return False
    hostname = parts.hostname
    if not hostname:
        return False
    return any(_host_matches_allowed(hostname, h) for h in allowed_hosts)


def _parse_url_policies_from_pins(data: object) -> dict[int, FleetUrlPolicy] | None:
    if not isinstance(data, dict):
        return None
    lanes = data.get("lanes")
    url_policy = data.get("url_policy")
    if not isinstance(lanes, dict) or not isinstance(url_policy, dict):
        return None
    policies: dict[int, FleetUrlPolicy] = {}
    for lane_name, raw_policy in url_policy.items():
        if not isinstance(lane_name, str) or not isinstance(raw_policy, dict):
            return None
        allowed = raw_policy.get("allowed_hosts")
        refer_lane = raw_policy.get("refer_to_lane")
        if (
            not isinstance(allowed, list)
            or not allowed
            or not all(isinstance(h, str) and h for h in allowed)
        ):
            return None
        if not isinstance(refer_lane, str) or not refer_lane.strip():
            return None
        lane_row = lanes.get(lane_name)
        refer_row = lanes.get(refer_lane)
        if not isinstance(lane_row, dict) or not isinstance(refer_row, dict):
            return None
        try:
            port = int(lane_row["port"])
            refer_port = int(refer_row["port"])
        except (KeyError, TypeError, ValueError):
            return None
        policies[port] = FleetUrlPolicy(
            lane=lane_name,
            port=port,
            allowed_hosts=tuple(allowed),
            refer_lane=refer_lane,
            refer_cdp_url=f"http://127.0.0.1:{refer_port}",
        )
    return policies


def _fleet_url_policies_by_port() -> dict[int, FleetUrlPolicy]:
    """URL policies keyed by guarded CDP port (call-time read, not cached)."""
    builtin = builtin_fleet_url_policy()
    fallback = {builtin.port: builtin}
    path = _ulg_pins_path()
    if path is None or not path.is_file():
        return fallback
    try:
        with path.open("rb") as f:
            data = tomllib.load(f)
    except (OSError, ValueError):
        return fallback
    parsed = _parse_url_policies_from_pins(data)
    if parsed is None:
        return fallback
    merged = dict(parsed)
    if builtin.port not in merged:
        merged[builtin.port] = builtin
    return merged


def fleet_url_refusal(port: int, url: str) -> FleetUrlRefused | None:
    """Return a refusal for guarded *port* when *url* is not permitted."""
    policy = _fleet_url_policies_by_port().get(port)
    if policy is None:
        return None
    if fleet_url_permitted(url, policy.allowed_hosts):
        return None
    return FleetUrlRefused(
        port=port,
        lane=policy.lane,
        host=_refusal_host(url),
        refer_lane=policy.refer_lane,
        refer_cdp_url=policy.refer_cdp_url,
    )


def fleet_url_policy_from_committed_pins() -> FleetUrlPolicy | None:
    """Fleet URL policy from committed ``pins.toml`` (tests; ``ULG_REPO`` unset ok)."""
    repo = Path(__file__).resolve().parents[2]
    path = repo / "services" / "jupiter-cdp" / "pins.toml"
    if not path.is_file():
        return None
    try:
        with path.open("rb") as f:
            data = tomllib.load(f)
    except (OSError, ValueError):
        return None
    policies = _parse_url_policies_from_pins(data)
    if policies is None:
        return None
    return policies.get(9222)


@dataclass(frozen=True)
class LaneInfo:
    intent: str
    suffix: str
    port: int
    profile: Path
    cdp_url: str
    reused: bool


# --------------------------------------------------------------------------- #
# Pure helpers (unit-tested)
# --------------------------------------------------------------------------- #
def resolve_suffix(intent: str, *, fresh: bool, taken: set[str]) -> str:
    """Map an intent to a profile suffix; --fresh mints the next free -N clone.

    ``taken`` is the set of suffixes whose profile lease is currently held, used
    only to pick the escape-hatch clone index deterministically.
    """
    base = INTENT_SUFFIX.get(intent, intent)
    if not base or "/" in base or base.startswith("."):
        raise LaneError(f"invalid intent/suffix: {intent!r}")
    if not fresh:
        return base
    n = 2
    while f"{base}-{n}" in taken:
        n += 1
    return f"{base}-{n}"


def profile_for(suffix: str) -> Path:
    return PRIMARY_PROFILE.parent / f"{PRIMARY_PROFILE.name}-{suffix}"


def lock_path_for(suffix: str) -> Path:
    return LANE_DIR / f"{suffix}.lock"


def select_free_port(is_listening, exclude: set[int]) -> int:
    """Lowest in-range port that is not listening and not excluded.

    ``is_listening(port) -> bool`` is injected so this stays pure/testable.
    """
    for port in PORT_RANGE:
        if port in exclude:
            continue
        if not is_listening(port):
            return port
    raise LaneError(f"no free CDP port in {PORT_RANGE.start}-{PORT_RANGE.stop - 1}")


def seed_profile_rsync_argv(source: Path, dest: Path) -> list[str]:
    """rsync argv for seeding a lane profile from PRIMARY (OptGuide excluded)."""
    return [
        "rsync",
        "-a",
        "--exclude=Singleton*",
        "--exclude=lockfile",
        "--exclude=.org.chromium.*",
        "--exclude=OptGuide*",
        "--exclude=optimization_guide_model_store",
        f"{source}/",
        f"{dest}/",
    ]


def chrome_launch_argv(port: int, profile: Path) -> list[str]:
    """Chrome argv for a CDP lane launch."""
    return [
        _CHROME_BIN,
        f"--remote-debugging-port={port}",
        "--remote-allow-origins=*",
        f"--user-data-dir={profile}",
        # Seats live on the X display cdp_display() names, never on the
        # compositor's Wayland socket (a:36969; see chrome_display_env).
        "--ozone-platform=x11",
        "--no-first-run",
        "--no-default-browser-check",
        "--disable-features=OptimizationGuideOnDeviceModel",
        "--disk-cache-size=134217728",
        "--media-cache-size=134217728",
        "--disable-background-timer-throttling",
        "--disable-backgrounding-occluded-windows",
        "--disable-renderer-backgrounding",
    ]


def scoped_launch_argv(argv: list[str], port: int) -> list[str]:
    """Wrap *argv* in a transient user scope so the host outlives its launcher's unit.

    Chrome's browser process re-parents itself into ``app-com.google.Chrome-*``
    but its renderer/gpu children stay in the launcher's cgroup; a
    ``systemctl kill`` of cdp-ask.service then takes every open CSE down with
    the service (a:36948 acceptance, 2026-09-30). ``systemd-run --scope`` execs
    Chrome in place (the Popen pid is still Chrome's) inside its own scope. No
    ``systemd-run`` on PATH ⇒ plain argv.
    """
    if shutil.which("systemd-run") is None:
        return argv
    return [
        "systemd-run",
        "--user",
        "--scope",
        "--quiet",
        "--collect",
        f"--unit=cdp-host-{port}-{int(time.time())}",
        *argv,
    ]


def parse_chrome_lane(cmdline: str) -> tuple[int | None, str | None]:
    """Extract (port, user_data_dir) from a Chrome cmdline blob.

    Chrome rewrites /proc/<pid>/cmdline into a single space-joined string, so we
    scan tokens rather than assuming NUL separation. Renderer/gpu children carry
    --type= and are rejected by the caller.
    """
    port: int | None = None
    udd: str | None = None
    tokens = cmdline.replace("\x00", " ").split()
    for idx, tok in enumerate(tokens):
        if tok.startswith("--remote-debugging-port="):
            with contextlib.suppress(ValueError):
                port = int(tok.split("=", 1)[1])
        elif tok.startswith("--user-data-dir="):
            udd = tok.split("=", 1)[1]
        elif tok == "--user-data-dir" and idx + 1 < len(tokens):
            udd = tokens[idx + 1]
    return port, udd


# --------------------------------------------------------------------------- #
# Ground-truth probes (Jupiter-local)
# --------------------------------------------------------------------------- #
def is_listening(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.settimeout(0.4)
        return s.connect_ex(("127.0.0.1", port)) == 0


PROC_ROOT: Path | None = None
SIGNAL_CHILD: Callable[[int], None] | None = None


def _proc_root(path: Path | None = None) -> Path:
    if path is not None:
        return path
    mod = Path("/proc")
    custom = PROC_ROOT
    return custom if custom is not None else mod


def _read_starttime_ticks(pid: int, *, proc_root: Path | None = None) -> int | None:
    root = _proc_root(proc_root)
    try:
        parts = (Path(root) / str(pid) / "stat").read_text().split()
        if len(parts) > 21:
            return int(parts[21])
    except (OSError, ValueError, IndexError):
        return None
    return None


def _read_scope_unit(pid: int, *, proc_root: Path | None = None) -> str:
    root = _proc_root(proc_root)
    scope = ""
    try:
        cg = (Path(root) / str(pid) / "cgroup").read_text().strip().splitlines()
        for line in cg:
            if "scope" in line or ".scope" in line:
                scope = line.split(":")[-1].split("/")[-1]
                break
    except OSError:
        scope = ""
    return scope


def launch_identity(pid: int, *, proc_root: Path | None = None) -> dict[str, object]:
    """Record starttime ticks and scope unit for a launched child the caller owns."""
    ticks = _read_starttime_ticks(pid, proc_root=proc_root)
    scope = _read_scope_unit(pid, proc_root=proc_root)
    return {"root_starttime_ticks": ticks, "scope_unit": scope}


def owned_process_group(pid: object) -> int:
    """Return ``pid``'s pgid when this process may signal it.

    Refusal sends no signal. ``scoped_launch_argv`` may prefix ``systemd-run
    --scope``, so Chrome can sit in a group led by another pid; ``pgid == pid``
    is not required. A pgid of 1, or the caller's own group, is never ours.
    """
    if type(pid) is not int or pid <= 1:
        raise SignalChildRefusedError(
            f"refusing signal: pid {pid!r} is not an int greater than 1"
        )
    try:
        pgid = os.getpgid(pid)
    except ProcessLookupError as exc:
        raise SignalChildRefusedError(
            f"refusing signal: pid {pid} has no process group"
        ) from exc
    if pgid <= 1:
        raise SignalChildRefusedError(
            f"refusing signal: pgid {pgid} is not a launched group"
        )
    caller_pgid = os.getpgid(0)
    if pgid == caller_pgid:
        raise SignalChildRefusedError(
            f"refusing signal: pgid {pgid} is the caller's process group"
        )
    return pgid


def _signal_owned_group(pid: int, sig: int) -> None:
    os.killpg(owned_process_group(pid), sig)


def _default_signal_child(pid: int) -> None:
    _signal_owned_group(pid, signal.SIGTERM)
    time.sleep(0.05)
    with contextlib.suppress(ProcessLookupError, SignalChildRefusedError):
        _signal_owned_group(pid, signal.SIGKILL)


def _resolve_signal_child(
    signal_child: Callable[[int], None] | None = None,
) -> Callable[[int], None]:
    if signal_child is not None:
        return signal_child
    custom = SIGNAL_CHILD
    if custom is not None:
        return custom
    return _default_signal_child


def verified_stop(
    row: dict,
    *,
    proc_root: Path | None = None,
    signal_child: Callable[[int], None] | None = None,
) -> str:
    """Stop Chrome when row identity matches live process; else refuse.

    Returns ``legacy`` (port kill, null ticks), ``refused`` (identity/signal guard),
    or ``stopped`` (TERM then KILL via ``owned_process_group``). Scoped
    ``cdp-host-*`` rows use the same group stop as other verified rows.
    """
    import logging
    import os

    from claude_bundles.cdp_registry.registry_module import registry_package

    log = logging.getLogger("cdp_registry")
    port = row.get("port")
    pid = row.get("chrome_pid")
    if os.environ.get("ULG_CDP_VERIFIED_STOP", "1") == "0":
        if isinstance(port, int):
            registry_package()._kill_listener(port)
        return "legacy"
    stored = row.get("root_starttime_ticks")
    if stored is None:
        if isinstance(port, int):
            registry_package()._kill_listener(port)
        return "legacy"
    if isinstance(pid, int) and pid <= 1:
        log.warning(
            "verified_stop_refused chrome_pid_not_signalable registration=%s chrome_pid=%s",
            row.get("registration_id"),
            pid,
        )
        return "refused"
    if not isinstance(pid, int):
        log.warning(
            "verified_stop_refused missing chrome_pid registration=%s",
            row.get("registration_id"),
        )
        return "refused"
    live = launch_identity(pid, proc_root=proc_root)
    if live.get("root_starttime_ticks") != stored:
        log.warning(
            "verified_stop_refused tick_mismatch registration=%s",
            row.get("registration_id"),
        )
        return "refused"
    killer = _resolve_signal_child(signal_child)
    try:
        killer(int(pid))
    except (ProcessLookupError, PermissionError, OSError) as exc:
        log.warning(
            "verified_stop_refused signal_failed registration=%s err=%s",
            row.get("registration_id"),
            exc,
        )
        return "refused"
    return "stopped"


def chrome_port_for_profile(profile: Path) -> int | None:
    """Return the debugging port of a live Chrome owning ``profile``, or None."""
    want = os.path.realpath(profile)
    proc = Path("/proc")
    for entry in proc.iterdir():
        if not entry.name.isdigit():
            continue
        try:
            blob = (entry / "cmdline").read_bytes().decode("utf-8", "replace")
        except OSError:
            continue
        if "--type=" in blob or "--remote-debugging-port=" not in blob:
            continue
        port, udd = parse_chrome_lane(blob)
        if port is None or udd is None:
            continue
        if os.path.realpath(udd) == want and is_listening(port):
            return port
    return None


# --------------------------------------------------------------------------- #
# Lock primitives
# --------------------------------------------------------------------------- #
def _open_lock(path: Path) -> int:
    LANE_DIR.mkdir(parents=True, exist_ok=True)
    # O_CLOEXEC: a detached Chrome must never inherit and thus extend the lease.
    return os.open(str(path), os.O_RDWR | os.O_CREAT | os.O_CLOEXEC, 0o644)


@contextlib.contextmanager
def _alloc_lock() -> Iterator[None]:
    fd = _open_lock(ALLOC_LOCK)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)  # serialize the choose+launch window
        yield
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


def _try_profile_lock_nb(suffix: str) -> int | None:
    """Non-blocking profile flock; returns fd on success, None if actively held."""
    fd = _open_lock(lock_path_for(suffix))
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return fd
    except OSError:
        os.close(fd)
        return None


def _try_profile_lock(suffix: str, *, queue_timeout_s: float) -> int:
    """Acquire the profile flock (LOCK_EX|LOCK_NB), queueing until timeout."""
    fd = _open_lock(lock_path_for(suffix))
    deadline = time.monotonic() + max(queue_timeout_s, 0.0)
    while True:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return fd
        except OSError:
            if time.monotonic() >= deadline:
                os.close(fd)
                raise LaneBusyError(
                    f"profile '{suffix}' is actively leased "
                    f"(queue timeout {queue_timeout_s}s); "
                    f"for a parallel lane use --fresh-profile"
                ) from None
            time.sleep(0.5)


def _claim_fresh_profile_lock(intent: str) -> tuple[int, str]:
    """Claim a fresh clone suffix under ``alloc.lock`` (caller must hold it).

    NB-acquires the profile flock and advances to the next ``-N`` index when the
    chosen suffix is already leased — prevents concurrent fresh callers from
    colliding on the same lowest free index (a:24854 / web review A1).
    """
    base = INTENT_SUFFIX.get(intent, intent)
    if not base or "/" in base or base.startswith("."):
        raise LaneError(f"invalid intent/suffix: {intent!r}")
    taken = held_suffixes()
    n = 2
    for _ in range(512):
        while f"{base}-{n}" in taken:
            n += 1
        suffix = f"{base}-{n}"
        fd = _try_profile_lock_nb(suffix)
        if fd is not None:
            return fd, suffix
        taken.add(suffix)
        n += 1
    raise LaneError(f"no free fresh profile for intent {intent!r}")


def _allocate_port_for_profile(
    suffix: str, profile: Path, *, launch: bool
) -> tuple[int, bool]:
    existing = chrome_port_for_profile(profile)
    if existing is not None:
        return existing, True
    if not launch:
        raise LaneError(f"no live Chrome for profile '{suffix}' and launch=False")
    from claude_bundles.cdp_registry.models import account_id_from_profile_suffix

    acct = _LAUNCH_ACCOUNT.get()
    if acct is None or not str(acct).strip():
        derived = account_id_from_profile_suffix(suffix)
        acct = derived if derived is not None else "default"
    display = cdp_display_for_account(acct)
    # Cross-exclude registry-reserved ports (F3 / thread 5262) so the legacy
    # intent allocator and cdp_registry cannot TOCTOU-collide on the same port.
    exclude = set(held_ports())
    with contextlib.suppress(Exception):
        from claude_bundles.cdp_registry import used_ports_snapshot

        exclude |= used_ports_snapshot()
    port = select_free_port(is_listening, exclude=exclude)
    with launch_display(display):
        _launch_chrome(port, profile)
    return port, False


def held_suffixes() -> set[str]:
    """Suffixes whose profile lease is currently held (LOCK_NB probe)."""
    taken: set[str] = set()
    if not LANE_DIR.exists():
        return taken
    for lf in LANE_DIR.glob("*.lock"):
        if lf.name == ALLOC_LOCK.name:
            continue
        fd = _open_lock(lf)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            fcntl.flock(fd, fcntl.LOCK_UN)  # free -> not held
        except OSError:
            taken.add(lf.stem)  # held by someone else
        finally:
            os.close(fd)
    return taken


# --------------------------------------------------------------------------- #
# Chrome lifecycle
# --------------------------------------------------------------------------- #
def _seed_profile(profile: Path, *, account_id: str | None = None) -> None:
    eff = resolve_effective_account_id(account_id, profile)
    if eff != "default":
        profile.mkdir(parents=True, exist_ok=True)
        return
    if (profile / "Default").exists():
        return
    profile.mkdir(parents=True, exist_ok=True)
    proc = subprocess.run(
        seed_profile_rsync_argv(PRIMARY_PROFILE, profile),
        check=False,
    )
    if proc.returncode != 0:
        partial = profile / "Default"
        if partial.exists():
            shutil.rmtree(partial)
        raise LaneError(f"seed_profile rsync failed: exit {proc.returncode}")


def _kill_lane_chrome(pid: int) -> None:
    """Tear down a Chrome we launched but cannot hand back (whole process group)."""
    with contextlib.suppress(OSError, ProcessLookupError):
        _signal_owned_group(pid, signal.SIGTERM)


def _launch_chrome(
    port: int,
    profile: Path,
    display: str | None = None,
    *,
    account_id: str | None = None,
) -> int:
    """Launch a detached Chrome (the warm resource) and wait until it listens.

    *display* is the admitted candidate. Omitted, the ``launch_display``
    context (set before port selection) wins, then ``cdp_display()``.
    Headroom is not probed here — fallover already ran.
    """
    from claude_bundles.x_display_capacity import (
        XDisplayCapacityError,
        chrome_cdp_log_path,
        listen_timeout_display_dead_message,
        listen_timeout_x_message,
        log_bytes_show_display_dead,
        log_bytes_show_x_exhaustion,
        require_cdp_display_reachable,
    )

    eff_acct = resolve_effective_account_id(account_id, profile)
    chosen = display if display is not None else _LAUNCH_DISPLAY.get()
    display_val = (
        cdp_display(chosen) if chosen is not None else cdp_display_for_account(eff_acct)
    )
    from claude_bundles.cdp_registry.models import (
        RegistryError,
        _load_accounts_config,
        _normalize_display_binding,
    )

    never_key = _normalize_display_binding(display_val)
    if never_key in _load_accounts_config().never:
        raise RegistryError(f"display {never_key} is forbidden for default CDP fleet")
    env = chrome_display_env(display_val)
    require_cdp_display_reachable(env=env)
    eff = resolve_effective_account_id(account_id, profile)
    _seed_profile(profile, account_id=eff)
    log = chrome_cdp_log_path(port)
    pre_size = Path(log).stat().st_size if Path(log).is_file() else 0
    with open(log, "ab") as logf:
        proc = subprocess.Popen(
            scoped_launch_argv(chrome_launch_argv(port, profile), port),
            stdout=logf,
            stderr=logf,
            stdin=subprocess.DEVNULL,
            # Detach the resource; close_fds so it never inherits the lock fd.
            start_new_session=True,
            close_fds=True,
            env=env,
        )
    deadline = time.monotonic() + _LAUNCH_WAIT_S
    while time.monotonic() < deadline:
        if is_listening(port):
            _seed_lane_session(port, proc.pid, account_id=eff)
            return proc.pid
        time.sleep(_POLL_MS / 1000)
    _kill_lane_chrome(proc.pid)
    if log_bytes_show_x_exhaustion(log, start_offset=pre_size):
        raise XDisplayCapacityError(listen_timeout_x_message(port, log))
    if log_bytes_show_display_dead(log, start_offset=pre_size):
        raise XDisplayCapacityError(
            listen_timeout_display_dead_message(port, log, display_val)
        )
    raise LaneError(f"Chrome on :{port} did not reach CDP in {_LAUNCH_WAIT_S}s")


def _seed_lane_session(port: int, pid: int, *, account_id: str | None = None) -> None:
    """Install the primary's live claude.ai cookies; tear the lane down on failure.

    The rsync in ``_seed_profile`` cannot carry the session — a running Chrome
    keeps cookies in memory, so the copied store is empty (see
    ``cdp_cookie_seed``). Failing here is deliberate: a signed-out lane dies
    later inside ``ensure_cowork_auto`` having already leaked a Chrome and a
    profile directory.
    """
    eff = resolve_effective_account_id(account_id)
    if eff != "default":
        seed_lane_cookies(port, account_id=eff)
        from claude_bundles.cdp_cookie_seed import read_session_cookies

        try:
            read_session_cookies(port)
        except CookieSeedError:
            _kill_lane_chrome(pid)
            raise
        return
    try:
        seed_lane_cookies(port, account_id="default")
    except CookieSeedError:
        _kill_lane_chrome(pid)
        raise


def _write_metadata(fd: int, info: dict) -> None:
    with contextlib.suppress(OSError):
        os.ftruncate(fd, 0)
        os.lseek(fd, 0, os.SEEK_SET)
        os.write(fd, (json.dumps(info) + "\n").encode())
        os.fsync(fd)


# --------------------------------------------------------------------------- #
# Public API
# --------------------------------------------------------------------------- #
@contextlib.contextmanager
def acquire_lane(
    intent: str,
    *,
    fresh: bool = False,
    queue_timeout_s: float = 120.0,
    launch: bool = True,
) -> Iterator[LaneInfo]:
    """Acquire a profile-keyed lane for the whole ``with`` block.

    The profile flock is held until the block exits (or the process dies), which
    is precisely the "active" lifetime. Chrome is left running on exit so the
    lane degrades to a reusable *dangling* state.
    """
    lock_fd = -1
    try:
        if fresh:
            with _alloc_lock():
                lock_fd, suffix = _claim_fresh_profile_lock(intent)
                profile = profile_for(suffix)
                port, reused = _allocate_port_for_profile(
                    suffix, profile, launch=launch
                )
                _write_metadata(
                    lock_fd,
                    {
                        "suffix": suffix,
                        "intent": intent,
                        "port": port,
                        "pid": os.getpid(),
                        "started_at": time.time(),
                    },
                )
        else:
            suffix = resolve_suffix(intent, fresh=False, taken=held_suffixes())
            profile = profile_for(suffix)
            lock_fd = _try_profile_lock(suffix, queue_timeout_s=queue_timeout_s)
            with _alloc_lock():
                port, reused = _allocate_port_for_profile(
                    suffix, profile, launch=launch
                )
                _write_metadata(
                    lock_fd,
                    {
                        "suffix": suffix,
                        "intent": intent,
                        "port": port,
                        "pid": os.getpid(),
                        "started_at": time.time(),
                    },
                )
        info = LaneInfo(
            intent=intent,
            suffix=suffix,
            port=port,
            profile=profile,
            cdp_url=f"http://127.0.0.1:{port}",
            reused=reused,
        )
        _emit("cdp.lane.acquired", info)
        try:
            yield info
        finally:
            _emit("cdp.lane.released", info)
    finally:
        if lock_fd >= 0:
            # LOCK_UN + close: the profile returns to dangling; Chrome stays warm.
            fcntl.flock(lock_fd, fcntl.LOCK_UN)
            os.close(lock_fd)


def held_ports() -> list[int]:
    """Ports recorded by currently-held profile leases (metadata read)."""
    ports: list[int] = []
    for suffix in held_suffixes():
        with contextlib.suppress(Exception):
            meta = json.loads(lock_path_for(suffix).read_text() or "{}")
            if isinstance(meta.get("port"), int):
                ports.append(meta["port"])
    return ports


def _emit(signal: str, info: LaneInfo) -> None:
    """Advisory event emit — best-effort, silent on failure (no events sock)."""
    sock_path = os.environ.get(
        "EVENTS_INGEST_SOCK", "/tmp/universal-protocol/events.sock"
    )
    payload = {
        "signal": signal,
        "source": "cdp-lane",
        "role": "observation",
        "scope": "node",
        "ts_unix_ms": int(time.time() * 1000),
        "payload": {
            "intent": info.intent,
            "suffix": info.suffix,
            "port": info.port,
            "reused": info.reused,
        },
    }
    with contextlib.suppress(Exception):
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
            s.settimeout(1.0)
            s.connect(sock_path)
            s.sendall((json.dumps(payload) + "\n").encode())


def _cdp_http_json(port: int, path: str, *, method: str = "GET") -> dict | list:
    import urllib.error
    import urllib.request

    url = f"http://127.0.0.1:{port}{path}"
    req = urllib.request.Request(url, method=method)
    with urllib.request.urlopen(req, timeout=5) as resp:  # noqa: S310
        raw = resp.read()
    return json.loads(raw.decode("utf-8"))


def open_cdp_tab_target(port: int, url: str) -> str:
    """Open a new CDP target on an existing host and return its target id."""
    from urllib.parse import quote

    refusal = fleet_url_refusal(port, url)
    if refusal is not None:
        raise refusal

    encoded = quote(url, safe="")
    created = _cdp_http_json(port, f"/json/new?{encoded}", method="PUT")
    if isinstance(created, dict) and created.get("id"):
        return str(created["id"])
    raise LaneError(f"CDP /json/new failed on port {port}")


def close_cdp_target(port: int, target_id: str) -> None:
    tid = str(target_id or "").strip()
    if not tid:
        return
    import urllib.error
    import urllib.request

    url = f"http://127.0.0.1:{port}/json/close/{tid}"
    req = urllib.request.Request(url, method="GET")
    with contextlib.suppress(urllib.error.URLError, OSError, TimeoutError):
        urllib.request.urlopen(req, timeout=5)  # noqa: S310
