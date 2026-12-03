"""Grok window slots (tracked config) and live routing (state file).

Config: ``config/grok-windows.json`` names grok window displays and CDP ports
fixed roles, and the initial default/insyncerator pair.

State: ``~/.gateway/grok-window-routing.json`` is rewritten atomically
(override with ``GROK_WINDOW_ROUTING_PATH`` or ``GATEWAY_HOME``; reads also
fall through to ``ULG_OPERATOR_HOME`` / ``/home/io`` when the service user
has no private file). Every document carries status-basis fields
(``as_of``, ``source``, ``scope``, ``epoch``) plus ``schema_version``,
``updated_at``, and ``updated_by``. Wake routing reads this file on each
turn. A missing file behaves as ``initial_state`` from the config
(epoch 0, source ``builtin``) — default spawn is display **14**, not 9.
Per-dispatch override: ``resolve_spawn_display(override)`` /
interlocutor ``target=display:N``.
"""

from __future__ import annotations

import json
import os
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

_SCOPE = "grok-window-routing"
_CONFIG_SCHEMA = 1
_ROUTING_SCHEMA = 2
_ROUTING_LEGACY_SCHEMA = 1
_PRESERVE_PREFERRED_SPAWN = object()


def _repo_root() -> Path:
    return Path(__file__).resolve().parents[2]


def config_path() -> Path:
    """Absolute path of the tracked Grok window slot file in this repository."""
    return _repo_root() / "config" / "grok-windows.json"


def _gateway_home() -> Path:
    """Real home that owns ``.gateway``, even when a dispatch overlay replaces ``HOME``.

    Order: ``GATEWAY_HOME`` (parent of ``.gateway`` **or** the ``.gateway`` dir
    itself) → ``Path.home()`` when it already has gateway state → login-uid home.
    """
    gateway_home = (os.environ.get("GATEWAY_HOME") or "").strip()
    if gateway_home:
        gh = Path(gateway_home).expanduser()
        if gh.name == ".gateway":
            return gh.parent
        return gh
    home = Path.home()
    if (home / ".gateway" / "agent-bus.yaml").is_file() or (
        home / ".gateway" / "grok-window-routing.json"
    ).is_file():
        return home
    try:
        import pwd

        real = Path(pwd.getpwuid(os.getuid()).pw_dir)
    except (KeyError, OSError):
        return home
    if (real / ".gateway").is_dir():
        return real
    return home


def _state_path_candidates() -> list[Path]:
    """Ordered paths for the live routing file (first existing wins on read)."""
    explicit = (os.environ.get("GROK_WINDOW_ROUTING_PATH") or "").strip()
    if explicit:
        return [Path(explicit).expanduser()]
    candidates: list[Path] = [_gateway_home() / ".gateway" / "grok-window-routing.json"]
    # Service users (cdp_ask on a relay host) often lack a private state file;
    # fall through to the operator gateway when that tree is visible.
    operator = (os.environ.get("ULG_OPERATOR_HOME") or "").strip()
    extras = [Path(operator)] if operator else []
    extras.append(Path("/home/io"))
    for base in extras:
        if not base:
            continue
        path = base.expanduser() / ".gateway" / "grok-window-routing.json"
        if path not in candidates:
            candidates.append(path)
    return candidates


def state_path() -> Path:
    """Path to the live routing file.

    Prefer an existing candidate (``GROK_WINDOW_ROUTING_PATH``, ``GATEWAY_HOME``,
    process/operator home). When none exist yet, return the primary write path
    under ``_gateway_home()`` so first ``write_routing`` still has a destination.
    """
    candidates = _state_path_candidates()
    for path in candidates:
        if path.is_file():
            return path
    return candidates[0]


def _norm(slug: str) -> str:
    return slug.strip().lower().replace("_", "-").replace(" ", "-")


def load_config() -> dict[str, Any]:
    """Load ``grok-windows.json`` and reject a missing or wrong-schema windows map."""
    data = json.loads(config_path().read_text(encoding="utf-8"))
    if data.get("schema_version") != _CONFIG_SCHEMA:
        raise ValueError(f"grok-windows.json schema_version must be {_CONFIG_SCHEMA}")
    windows = data.get("windows")
    if not isinstance(windows, dict) or not windows:
        raise ValueError("grok-windows.json windows missing")
    return data


def _window_ids(config: dict[str, Any]) -> dict[str, int]:
    out: dict[str, int] = {}
    for key, row in config["windows"].items():
        out[str(key).lstrip(":")] = int(row["cdp_port"])
    return out


def _promote_pair_window_ids(config: dict[str, Any]) -> dict[str, int]:
    """gc1/gc2 displays only; auxiliary slots (e.g. gw3 on :14) stay out of promote()."""
    out: dict[str, int] = {}
    for key, row in config["windows"].items():
        slot = str(row.get("slot") or "").strip().lower()
        if slot in {"gc1", "gc2"}:
            out[str(key).lstrip(":")] = int(row["cdp_port"])
    if len(out) != 2:
        raise ValueError("promote pair requires exactly two gc1/gc2 windows")
    return out


def configured_grok_window_displays() -> frozenset[str]:
    """Display numbers registered in grok-windows.json (list/spawn/retire)."""
    try:
        config = load_config()
    except (OSError, ValueError, json.JSONDecodeError):
        return frozenset()
    return frozenset(_window_ids(config))


def configured_grok_cdp_ports() -> frozenset[int]:
    """CDP ports for every window row in ``grok-windows.json`` (explicit set)."""
    return frozenset(_window_ids(load_config()).values())


def cdp_port_for_display(display: str) -> int | None:
    """Return the configured CDP port for an X11 display number.

    Reads ``config/grok-windows.json``. Unknown displays and unreadable
    config return None so callers can keep an explicit port.
    """
    key = str(display or "").strip().lstrip(":")
    if not key:
        return None
    try:
        ports = _window_ids(load_config())
    except (OSError, ValueError, json.JSONDecodeError):
        return None
    return ports.get(key)


def _require_window(config: dict[str, Any], value: object) -> str:
    display = str(value or "").strip().lstrip(":")
    if display not in _window_ids(config):
        raise ValueError(f"unknown grok window {value!r}")
    return display


def mailbox_canonical(slug: str) -> str | None:
    """Return the mailbox canonical slug when ``slug`` is a member, else None."""
    config = load_config()
    box = config["mailbox"]
    key = _norm(slug)
    members = {_norm(m) for m in box["members"]}
    if key in members:
        return str(box["canonical"])
    return None


def mailbox_members(slug: str) -> list[str]:
    """Return mailbox member slugs when ``slug`` belongs to that mailbox."""
    config = load_config()
    box = config["mailbox"]
    key = _norm(slug)
    members = sorted({_norm(m) for m in box["members"]})
    if key in members or key == _norm(str(box["canonical"])):
        return members
    return [key] if key else []


def _builtin_state(config: dict[str, Any]) -> dict[str, Any]:
    initial = config["initial_state"]
    now = "1970-01-01T00:00:00+00:00"
    body: dict[str, Any] = {
        "schema_version": _ROUTING_SCHEMA,
        "epoch": 0,
        "as_of": now,
        "source": "builtin",
        "scope": _SCOPE,
        "updated_at": now,
        "updated_by": "builtin",
        "default_window": _require_window(config, initial["default_window"]),
        "insyncerator_window": _require_window(config, initial["insyncerator_window"]),
    }
    # Operator default spawn (display 14 / gw3) must survive a missing state file
    # so remote cdp_ask builtin fallback does not resurrect display 9.
    if initial.get("preferred_spawn") is not None:
        body["preferred_spawn"] = _require_window(config, initial["preferred_spawn"])
    return body


def resolve_spawn_display(override: str | None = None) -> str:
    """Display for a Grok Bot spawn: explicit override → preferred_spawn → default_window.

    ``override`` is the per-dispatch window (e.g. interlocutor ``target=display:N``).
    Callers that omit it follow live routing (or builtin initial_state).
    """
    config = load_config()
    if override is not None and str(override).strip():
        return _require_window(config, override)
    state = load_routing()
    preferred = state.get("preferred_spawn")
    if preferred is not None and str(preferred).strip():
        return _require_window(config, preferred)
    return _require_window(config, state["default_window"])


def validate_state(raw: object, *, config: dict[str, Any] | None = None) -> dict[str, Any]:
    """Return a normalized state dict or raise ValueError."""
    cfg = config if config is not None else load_config()
    if not isinstance(raw, dict):
        raise ValueError("routing state must be an object")
    required = (
        "schema_version",
        "epoch",
        "as_of",
        "source",
        "scope",
        "updated_at",
        "updated_by",
        "default_window",
        "insyncerator_window",
    )
    missing = [key for key in required if key not in raw]
    if missing:
        raise ValueError(f"routing state missing {missing}")
    schema_in = int(raw["schema_version"])
    if schema_in not in {_ROUTING_SCHEMA, _ROUTING_LEGACY_SCHEMA}:
        raise ValueError(
            f"routing state schema_version must be {_ROUTING_LEGACY_SCHEMA} or {_ROUTING_SCHEMA}"
        )
    if str(raw["scope"]) != _SCOPE:
        raise ValueError("routing state scope must be grok-window-routing")
    epoch = int(raw["epoch"])
    if epoch < 0:
        raise ValueError("routing state epoch must be >= 0")
    out: dict[str, Any] = {
        "schema_version": _ROUTING_SCHEMA,
        "epoch": epoch,
        "as_of": str(raw["as_of"]),
        "source": str(raw["source"]),
        "scope": _SCOPE,
        "updated_at": str(raw["updated_at"]),
        "updated_by": str(raw["updated_by"]),
        "default_window": _require_window(cfg, raw["default_window"]),
        "insyncerator_window": _require_window(cfg, raw["insyncerator_window"]),
    }
    if "preferred_spawn" in raw and raw.get("preferred_spawn") is not None:
        out["preferred_spawn"] = _require_window(cfg, raw["preferred_spawn"])
    return out


def load_routing() -> dict[str, Any]:
    """Validated live state, or the config's initial state when no file exists."""
    config = load_config()
    path = state_path()
    if not path.is_file():
        return validate_state(_builtin_state(config), config=config)
    return validate_state(json.loads(path.read_text(encoding="utf-8")), config=config)


def binding_for_from_state(state: dict[str, Any], agent: str) -> dict[str, Any] | None:
    """Window for one recipient using a pre-loaded routing ``state`` snapshot."""
    config = load_config()
    key = _norm(agent)
    ports = _window_ids(config)
    fixed_raw = config.get("fixed_roles") or {}
    fixed = {_norm(name): _require_window(config, disp) for name, disp in fixed_raw.items()}
    sync = {_norm(name) for name in config["sync_agents"]}
    default_agents = {_norm(name) for name in config["default_agents"]}
    if key in fixed:
        display = fixed[key]
    elif key in sync:
        display = state["insyncerator_window"]
    elif key in default_agents:
        display = state["default_window"]
    else:
        return None
    slot = config["windows"][display]
    return {
        "agent": key,
        "display": display,
        "cdp_port": ports[display],
        "slot": slot.get("slot"),
        "title": "",
        "surface": "grok",
        "epoch": state["epoch"],
        "as_of": state["as_of"],
        "source": state["source"],
        "scope": state["scope"],
    }


def binding_for(agent: str) -> dict[str, Any] | None:
    """Window for one recipient. Fixed roles beat the moving seats."""
    return binding_for_from_state(load_routing(), agent)


def _preferred_spawn_preserved(*, config: dict[str, Any], path: Path) -> str | None:
    if not path.is_file():
        return None
    try:
        prior = validate_state(json.loads(path.read_text(encoding="utf-8")), config=config)
    except (ValueError, json.JSONDecodeError, OSError):
        return None
    return prior.get("preferred_spawn")


def write_routing(
    *,
    default_window: str,
    insyncerator_window: str,
    source: str,
    updated_by: str | None = None,
    preferred_spawn: str | None | object = _PRESERVE_PREFERRED_SPAWN,
) -> dict[str, Any]:
    """Validate and atomically replace the state file. Epoch increments."""
    config = load_config()
    current_epoch = 0
    path = state_path()
    preserved_pref = _preferred_spawn_preserved(config=config, path=path)
    if path.is_file():
        try:
            current_epoch = int(validate_state(json.loads(path.read_text(encoding="utf-8")), config=config)["epoch"])
        except (ValueError, json.JSONDecodeError, OSError):
            current_epoch = 0
    now = datetime.now(UTC).isoformat()
    body: dict[str, Any] = {
        "schema_version": _ROUTING_SCHEMA,
        "epoch": current_epoch + 1,
        "as_of": now,
        "source": source,
        "scope": _SCOPE,
        "updated_at": now,
        "updated_by": updated_by or os.environ.get("USER") or "agent",
        "default_window": default_window,
        "insyncerator_window": insyncerator_window,
    }
    if preferred_spawn is not _PRESERVE_PREFERRED_SPAWN:
        if preferred_spawn is not None:
            body["preferred_spawn"] = preferred_spawn
    elif preserved_pref is not None:
        body["preferred_spawn"] = preserved_pref
    state = validate_state(body, config=config)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(state, indent=2) + "\n", encoding="utf-8")
    tmp.replace(path)
    return state


def write_preferred_spawn(
    *,
    preferred_spawn: str,
    source: str,
    updated_by: str | None = None,
    emit: bool = True,
) -> dict[str, Any]:
    """Set ``preferred_spawn`` without changing home/insyncerator windows."""
    from cursor_bridge.grok_routing_events import emit_preferred_spawn_written

    config = load_config()
    display = _require_window(config, preferred_spawn)
    current = load_routing()
    actor = updated_by or os.environ.get("USER") or "agent"
    state = write_routing(
        default_window=current["default_window"],
        insyncerator_window=current["insyncerator_window"],
        source=source,
        updated_by=actor,
        preferred_spawn=display,
    )
    if emit:
        emit_preferred_spawn_written(
            preferred_spawn=display,
            epoch=int(state["epoch"]),
            authority="grok-window-routing",
            projection="spawn",
            recovery="write_preferred_spawn",
            updated_by=actor,
            source=source,
        )
    return state


def _agent_bus_db_path() -> Path:
    return _gateway_home() / ".agent-bus" / "messages.db"


def _append_subscription_identity(
    *,
    agent: str,
    thread_scope: str,
    surface: str,
    display: str,
    title: str | None,
    agent_id: str | None,
    bound_by: str,
    evidence: str,
) -> bool:
    """Append a row under the exact ``agent`` key (mailbox aliases keep their row)."""
    from agent_bus_store.db.connection import write_connect

    with write_connect() as conn:
        current = conn.execute(
            "SELECT state, surface, display, title, agent_id "
            "FROM agent_endpoint_subscriptions "
            "WHERE agent=? AND thread_scope=? ORDER BY id DESC LIMIT 1",
            (agent, thread_scope),
        ).fetchone()
        if current is not None and current["state"] == "subscribed":
            if (
                str(current["surface"]) == surface
                and str(current["display"]) == display
                and (current["title"] or None) == (title or None)
                and (current["agent_id"] or None) == (agent_id or None)
            ):
                return False
        conn.execute(
            "INSERT INTO agent_endpoint_subscriptions "
            "(agent, thread_scope, state, surface, display, title, agent_id, bound_by, evidence) "
            "VALUES (?,?,?,?,?,?,?,?,?)",
            (
                agent,
                thread_scope,
                "subscribed",
                surface,
                display,
                title,
                agent_id,
                bound_by,
                evidence,
            ),
        )
    return True


def sync_endpoint_subscriptions(*, updated_by: str | None = None) -> dict[str, Any]:
    """Append subscription rows so DB display matches live grok window routing."""
    from agent_bus_store.db.endpoint_subscriptions import (
        list_subscriptions,
        subscribe_endpoint,
    )
    from agent_seat.registry import STAGE_MANAGER_ADDRESSES, normalize_bus_address

    state = load_routing()
    config = load_config()
    default_home = state["default_window"]
    insync_home = state["insyncerator_window"]
    sync_agents = {_norm(name) for name in config["sync_agents"]}
    stage_agents = {_norm(a) for a in STAGE_MANAGER_ADDRESSES} | {"grok-bot"}
    evidence = f"grok-window-routing epoch={state['epoch']}"
    bound_by = updated_by or os.environ.get("USER") or "promote"

    db_path = _agent_bus_db_path()
    prev_db = os.environ.get("AGENT_BUS_DB_PATH")
    os.environ["AGENT_BUS_DB_PATH"] = str(db_path)
    updated: list[str] = []
    try:
        for row in list_subscriptions():
            if row.get("state") != "subscribed":
                continue
            agent = str(row.get("agent") or "")
            key = _norm(agent)
            if key in stage_agents:
                display = default_home
                title = "Stage Manager (gc1)"
            elif key in sync_agents:
                display = insync_home
                title = row.get("title") or "insyncerator"
            else:
                continue
            scope = str(row["thread_scope"])
            surface = str(row["surface"])
            agent_id = row.get("agent_id")
            if _norm(normalize_bus_address(agent)) != key:
                if _append_subscription_identity(
                    agent=agent,
                    thread_scope=scope,
                    surface=surface,
                    display=display,
                    title=title,
                    agent_id=agent_id,
                    bound_by=bound_by,
                    evidence=evidence,
                ):
                    updated.append(f"{agent}:{scope}")
                continue
            result = subscribe_endpoint(
                agent=agent,
                thread_scope=scope,
                surface=surface,
                display=display,
                title=title,
                agent_id=agent_id,
                bound_by=bound_by,
                evidence=evidence,
            )
            if result.get("appended"):
                updated.append(f"{agent}:{scope}")
    finally:
        if prev_db is None:
            os.environ.pop("AGENT_BUS_DB_PATH", None)
        else:
            os.environ["AGENT_BUS_DB_PATH"] = prev_db
    return {"updated": updated, "default_window": default_home, "insyncerator_window": insync_home}


def promote(display: str, *, updated_by: str | None = None) -> dict[str, Any]:
    """Make ``display`` the grok-bot home and park insyncerator on the other gc1/gc2 window."""
    config = load_config()
    pair = _promote_pair_window_ids(config)
    home = str(display or "").strip().lstrip(":")
    if home not in pair:
        raise ValueError(f"promote expects a gc1/gc2 window, not {display!r}")
    ids = [key for key in pair if key != home]
    assert len(ids) == 1
    state = write_routing(
        default_window=home,
        insyncerator_window=ids[0],
        source="promote",
        updated_by=updated_by,
    )
    sync_endpoint_subscriptions(updated_by=updated_by)
    return state


def status() -> dict[str, Any]:
    """Config slots plus the live routing state."""
    config = load_config()
    state = load_routing()
    return {
        "config_path": str(config_path()),
        "state_path": str(state_path()),
        "windows": config["windows"],
        "fixed_roles": config["fixed_roles"],
        "state": state,
        "routes": {
            "grok-bot": binding_for("grok-bot"),
            "impresario": binding_for("impresario"),
            "insyncerator": binding_for("insyncerator"),
            "grok-bot-gc1": binding_for("grok-bot-gc1"),
            "grok-bot-gc2": binding_for("grok-bot-gc2"),
            "grok-coordinator-1": binding_for("grok-coordinator-1"),
            "stage-manager": binding_for("stage-manager"),
            "syncerator": binding_for("syncerator"),
        },
    }
