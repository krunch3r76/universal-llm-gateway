"""IDE-parity agent context for cursor-sdk bridge dispatches.

Loads the same ambient Cursor settings layers as the IDE Composer seat:
project rules (repo + parent traversal), user rules, team/plugins, and the
vortex MCP stdio surface used in ``~/.cursor/mcp.json``.

SDK dispatches use ``scripts/mcp-fastmcp-remote-bridge.py`` — a thin launcher
around upstream ``fastmcp-remote`` (Track 3). Cursor steady-state remains
direct HTTPS; stdio is fallback / SDK lane only.
"""

from __future__ import annotations

import os
import shutil
import sys
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from cursor_capabilities.model_pools import is_other_models_pool
from cursor_sdk.types import (
    AgentOptions,
    LocalAgentOptions,
    LocalAgentStoreConfig,
    ModelSelection,
    StdioMcpServerConfig,
)

from services.git_integration_worker.cursor_home import observed_home_kind
from services.git_integration_worker.cursor_sdk_substrate_tools import (
    SubstrateDispatchContext,
    merge_substrate_tools,
)
from services.git_integration_worker.cursor_sdk_usage_extract import (
    mint_local_agent_id,
)

_VORTEX_MCP_SERVER = "vortex-code"
_MCP_BRIDGE_RELPATH = Path("scripts/mcp-fastmcp-remote-bridge.py")
_FASTMCP_REMOTE_CMD = "fastmcp-remote"
_SETTING_SOURCES: tuple[str, ...] = ("all",)
_BARE_SETTING_SOURCES: tuple[str, ...] = ("user",)
ULG_MCP_CONTRACT_ENV = "ULG_MCP_CONTRACT"
ULG_MCP_READ_ONLY_ENV = "ULG_MCP_READ_ONLY"
CURSOR_SDK_DISPATCH_ID_ENV = "CURSOR_SDK_DISPATCH_ID"
ULG_STEER_SPOOL_DIR_ENV = "ULG_STEER_SPOOL_DIR"
_JOB_MCP_FILTER: frozenset[str] = frozenset({"implement", "pure-mechanical"})
_MCP_YAML_REL = Path(".gateway") / "mcp.yaml"
_CURSOR_XDG_AUTH = Path(".config") / "cursor" / "auth.json"
CURSOR_API_KEY_OTHER_MODELS_ENV = "CURSOR_API_KEY_OTHER_MODELS"
_SECRETS_ENV_HINT = "~/.gateway/secrets.env"

# Bearer tokens GIW resolves for MCP; must not reach cursor-sdk agent shells.
# The stdio MCP bridge receives ``MCP_TOKEN`` via ``StdioMcpServerConfig.env``
# only (``build_mcp_servers`` / ``_resolve_mcp_token_env``).
SDK_AGENT_STRIPPED_ENV_KEYS: frozenset[str] = frozenset(
    {"MCP_AUTH_TOKEN", "MCP_TOKEN"}
)

# Public built-in tool names are lowercase (e.g. "task", not "Task"). A wrong case or
# unknown name raises ConfigurationError at Agent.create via the bridge validator;
# invalid names are not silently ignored.
CURSOR_SDK_DISALLOWED_BUILTIN_TOOLS: tuple[str, ...] = ("task",)
CURSOR_SDK_READ_ONLY_DISALLOWED_TOOLS: tuple[str, ...] = (
    "edit",
    "delete",
    "applyAgentDiff",
    "generateImage",
)


def read_only_from_env(env: Mapping[str, str] | None = None) -> bool:
    """True only when ``ULG_MCP_READ_ONLY`` is exactly ``"1"``."""
    source = env if env is not None else os.environ
    return (source.get(ULG_MCP_READ_ONLY_ENV) or "").strip() == "1"


def cursor_sdk_disallowed_tools(*, read_only: bool) -> tuple[str, ...]:
    """Built-in tools denied for one dispatch (SDK ``disallowed_tools`` wire)."""
    if read_only:
        return CURSOR_SDK_DISALLOWED_BUILTIN_TOOLS + CURSOR_SDK_READ_ONLY_DISALLOWED_TOOLS
    return CURSOR_SDK_DISALLOWED_BUILTIN_TOOLS


@dataclass(frozen=True, slots=True)
class CursorApiKeyResolution:
    """Effective Cursor credential for one dispatch — provenance only in logs."""

    provenance: str
    api_key: str | None = None


class CursorSdkParityError(ValueError):
    """Pre-flight parity failure — fail closed at dispatch admit."""


def _operator_home(real_home: Path | str | None = None) -> Path:
    if real_home is not None:
        return Path(real_home).expanduser()
    return Path(os.environ.get("HOME") or "~").expanduser()


def _parse_secrets_env_value(raw: str) -> str:
    """Strip one secrets.env value: quotes, or an unquoted ``#`` comment."""
    value = raw.strip()
    if len(value) >= 2 and value[0] in {"'", '"'}:
        quote = value[0]
        end = value.find(quote, 1)
        if end != -1:
            return value[1:end]
    return value.split("#", 1)[0].strip()


def load_cursor_secrets_env(real_home: Path | str | None = None) -> dict[str, str]:
    """Read ``~/.gateway/secrets.env`` for this operator home.

    git_integration_worker is a long-lived process, so ``os.environ`` stays
    frozen at startup. Callers overlay this file on each key lookup so an
    edit is visible on the next cursor-sdk dispatch. A missing file, or a
    delete between the existence check and the read, yields an empty map.
    """
    path = _operator_home(real_home) / ".gateway" / "secrets.env"
    if not path.is_file():
        return {}
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except FileNotFoundError:
        return {}
    parsed: dict[str, str] = {}
    for raw_line in lines:
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export ") :].strip()
        if "=" not in line:
            continue
        key, raw_value = line.split("=", 1)
        key = key.strip()
        if key:
            parsed[key] = _parse_secrets_env_value(raw_value)
    return parsed


def effective_cursor_key_env(
    *,
    real_home: Path | str | None = None,
    env: Mapping[str, str] | None = None,
) -> Mapping[str, str]:
    """Env map for Cursor key resolution. Does not write ``os.environ``.

    An explicit *env* is the hermetic test seam and is returned as-is unless
    *real_home* also points at a ``secrets.env`` on disk, in which case that
    file wins. Production (*env* is None) copies ``os.environ`` and overlays
    the live file so a rotated key beats the daemon's startup environment.
    """
    secrets = _operator_home(real_home) / ".gateway" / "secrets.env"
    if env is not None:
        if real_home is not None and secrets.is_file():
            merged = dict(env)
            merged.update(load_cursor_secrets_env(real_home))
            return merged
        return env
    merged = dict(os.environ)
    merged.update(load_cursor_secrets_env(real_home))
    return merged


def _observe_home(real_home: Path | str | None = None) -> tuple[Path, str]:
    """Return ``(home, observed_home_kind)`` for the path a token/auth read uses."""
    home = _operator_home(real_home)
    return home, observed_home_kind(home)


def _read_mcp_yaml_scalar(home: Path, key: str) -> str:
    yaml_path = home / _MCP_YAML_REL
    if not yaml_path.is_file():
        return ""
    prefix = f"{key}:"
    for raw_line in yaml_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or not line.startswith(prefix):
            continue
        value = line.split(":", 1)[1].split("#", 1)[0].strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in {"'", '"'}:
            value = value[1:-1]
        return value.strip()
    return ""


def resolve_mcp_token(*, real_home: Path | str | None = None) -> tuple[str, str]:
    """Return ``(token, source_label)`` for vortex MCP auth."""
    for env_key in ("MCP_TOKEN", "MCP_AUTH_TOKEN"):
        value = os.environ.get(env_key, "").strip()
        if value:
            return value, f"env:{env_key}"

    home = _operator_home(real_home)
    token_env_name = _read_mcp_yaml_scalar(home, "auth_token_env").strip()
    if token_env_name:
        from_env = os.environ.get(token_env_name, "").strip()
        if from_env:
            return from_env, f"env:{token_env_name}"

    from_yaml = _read_mcp_yaml_scalar(home, "auth_token").strip()
    if from_yaml:
        return from_yaml, "yaml:auth_token"

    return "", f"miss:observed_home_kind={observed_home_kind(home)}"


def resolve_cursor_auth_source(*, real_home: Path | str | None = None) -> str:
    """Return how this dispatch will authenticate to Cursor (env key or auth.json).

    ``CURSOR_API_KEY`` is read from the live ``secrets.env`` overlay, not the
    worker's startup ``os.environ``, so a file edit counts without a recycle.
    """
    if effective_cursor_key_env(real_home=real_home).get("CURSOR_API_KEY", "").strip():
        return "env:CURSOR_API_KEY"
    auth_path = _operator_home(real_home) / _CURSOR_XDG_AUTH
    if auth_path.is_file():
        return f"file:{auth_path}"
    return ""


def resolve_cursor_api_key(
    resolved_model: str,
    *,
    real_home: Path | str | None = None,
    env: Mapping[str, str] | None = None,
) -> CursorApiKeyResolution:
    """Resolve effective Cursor auth for *resolved_model* without mutating GIW env.

    Both pools read the live ``~/.gateway/secrets.env`` overlay (see
    :func:`effective_cursor_key_env`). Other Models pool members require
    ``CURSOR_API_KEY_OTHER_MODELS`` and carry it on ``AgentOptions.api_key``.
    Primary-pool models (Composer, Grok, …) do the same with ``CURSOR_API_KEY``
    when it is set. ``api_key=None`` remains only for the ``auth.json`` file
    fallback, which the bridge would otherwise prefer over a stale OAuth copy.
    """
    environ = effective_cursor_key_env(real_home=real_home, env=env)
    if is_other_models_pool(resolved_model):
        secondary = environ.get(CURSOR_API_KEY_OTHER_MODELS_ENV, "").strip()
        if not secondary:
            raise CursorSdkParityError(
                f"Other Models dispatch requires {CURSOR_API_KEY_OTHER_MODELS_ENV} "
                f"in the git-integration-worker unit environment "
                f"(e.g. {_SECRETS_ENV_HINT})"
            )
        return CursorApiKeyResolution(
            provenance=f"env:{CURSOR_API_KEY_OTHER_MODELS_ENV}",
            api_key=secondary,
        )
    primary = environ.get("CURSOR_API_KEY", "").strip()
    if primary:
        return CursorApiKeyResolution(provenance="env:CURSOR_API_KEY", api_key=primary)
    auth_path = _operator_home(real_home) / _CURSOR_XDG_AUTH
    if auth_path.is_file():
        return CursorApiKeyResolution(provenance=f"file:{auth_path}")
    home = _operator_home(real_home)
    raise CursorSdkParityError(
        "Cursor credential not configured — set CURSOR_API_KEY or "
        f"seed {auth_path} "
        f"(observed_home_kind={observed_home_kind(home)})"
    )


def resolve_fastmcp_remote_cmd() -> str:
    """Locate ``fastmcp-remote`` for parity + stdio exec.

    Prefer ``PATH``, then the active interpreter's venv ``bin/``. GIW's
    systemd unit historically omitted the venv from ``PATH`` while still
    launching via ``~/.venvs/universal/bin/python`` — ``shutil.which`` alone
    then 422s every nested cursor-sdk submit (a:26890) even when the
    package is installed next to that interpreter.
    """
    found = shutil.which(_FASTMCP_REMOTE_CMD)
    if found:
        return found
    # Prefer sys.prefix (venv root); avoid Path(sys.executable).resolve()
    # which follows the python symlink into /usr/bin and loses the venv.
    candidates = (
        Path(sys.prefix) / "bin" / _FASTMCP_REMOTE_CMD,
        Path(sys.executable).parent / _FASTMCP_REMOTE_CMD,
    )
    for candidate in candidates:
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return str(candidate)
    raise CursorSdkParityError(
        f"{_FASTMCP_REMOTE_CMD} not on PATH or under sys.prefix/bin — "
        "install fastmcp-remote==4.1.0 into the active venv"
    )


def resolve_mcp_bridge(source_repo: Path) -> Path:
    """Return the vortex stdio bridge script; fail closed at parity checks."""
    bridge = (source_repo / _MCP_BRIDGE_RELPATH).resolve()
    if not bridge.is_file():
        raise CursorSdkParityError(f"vortex MCP bridge missing: {bridge}")
    resolve_fastmcp_remote_cmd()
    return bridge


def validate_dispatch_context(
    source_repo: Path,
    *,
    resolved_model: str | None = None,
    real_home: Path | str | None = None,
) -> dict[str, object]:
    """Verify IDE-parity substrate before admitting a dispatch."""
    home, home_kind = _observe_home(real_home)
    bridge = resolve_mcp_bridge(source_repo)
    remote_cmd = resolve_fastmcp_remote_cmd()

    token, token_source = resolve_mcp_token(real_home=home)
    if not token:
        raise CursorSdkParityError(
            "MCP token not configured — set MCP_TOKEN/MCP_AUTH_TOKEN or "
            f"{home / _MCP_YAML_REL} auth_token/auth_token_env "
            f"(observed_home_kind={home_kind})"
        )

    if resolved_model is not None:
        key_res = resolve_cursor_api_key(resolved_model, real_home=home)
        cursor_auth = key_res.provenance
    else:
        cursor_auth = resolve_cursor_auth_source(real_home=home)
        if not cursor_auth:
            raise CursorSdkParityError(
                "Cursor credential not configured — set CURSOR_API_KEY or "
                f"seed {home / _CURSOR_XDG_AUTH} "
                f"(observed_home_kind={home_kind})"
            )

    user_rules = home / ".cursor" / "rules"
    return {
        "setting_sources": list(_SETTING_SOURCES),
        "mcp_server": _VORTEX_MCP_SERVER,
        "mcp_bridge": str(bridge),
        "mcp_remote_cmd": remote_cmd,
        "mcp_token_source": token_source,
        "cursor_auth_source": cursor_auth,
        "user_rules_dir_present": user_rules.is_dir(),
        "observed_home_kind": home_kind,
        "observed_home": str(home),
    }


def _resolve_mcp_token_env(*, real_home: Path | str | None = None) -> dict[str, str]:
    """Env for the stdio MCP bridge subprocess.

    cursor-sdk passes ``StdioMcpServerConfig.env`` as the *complete* subprocess
    environment (not a merge). A token-only dict breaks bridge startup: the
    launcher imports ``services.*`` and ``transport_utils``, which require the
    universal venv ``sitecustomize`` / ``PYTHONPATH`` from the parent env.
    """
    env = {
        k: v
        for k, v in os.environ.items()
        if isinstance(v, str) and k not in SDK_AGENT_STRIPPED_ENV_KEYS
    }
    mcp_url = os.environ.get("MCP_URL", "").strip()
    if mcp_url:
        env["MCP_URL"] = mcp_url
    token, _source = resolve_mcp_token(real_home=real_home)
    if token:
        env["MCP_TOKEN"] = token
    return env


def build_local_agent_options(
    dispatch_workspace: Path,
    *,
    workspace_root: Path | None = None,
    state_root: Path | str | None = None,
    bare: bool = False,
) -> LocalAgentOptions:
    """Mirror IDE Composer ambient settings; cwd = dispatch write-surface anchor.

    When ``workspace_root`` differs from ``dispatch_workspace`` (hub Lane-A with a
    shared projects-root cwd, Lane-A satellite, or any path where the workspace
    policy root != write surface), the control repo is exposed via ``local.dirs``
    — cursor-sdk's typed multi-root field for exposing a workspace's control repo
    alongside its write surface.
    When ``bare=True`` (``contract=bare``), ``setting_sources`` is restricted to
    ``("user",)`` so project/workspace rules and plugins are not loaded while
    explicitly staged user-layer skills remain discoverable.
    """
    store = None
    if state_root is not None:
        store = LocalAgentStoreConfig(
            type="sqlite",
            root_dir=str(Path(state_root).resolve()),
        )
    cwd = str(dispatch_workspace.resolve())
    dirs: tuple[str, ...] | None = None
    if workspace_root is not None:
        repo_path = str(workspace_root.resolve())
        if repo_path != cwd:
            dirs = (repo_path,)
    return LocalAgentOptions(
        cwd=cwd,
        dirs=dirs,
        setting_sources=_BARE_SETTING_SOURCES if bare else _SETTING_SOURCES,
        store=store,
    )


def steer_spool_dir() -> Path:
    """Per-dispatch steer spool root (bridge reads via ``ULG_STEER_SPOOL_DIR``)."""
    data_dir = Path(
        os.environ.get("DATA_DIR", str(Path.home() / ".gateway"))
    ).expanduser()
    return data_dir / "steer-spool"


def build_mcp_servers(
    source_repo: Path,
    *,
    real_home: Path | str | None = None,
    handoff_contract: str | None = None,
    substrate_ctx: SubstrateDispatchContext | None = None,
    read_only: bool = False,
) -> dict[str, StdioMcpServerConfig]:
    """Stdio vortex MCP via ``fastmcp-remote`` bridge (see module docstring).

    Registers one bearer-injected ``vortex-code`` server on ``/mcp/code``.
    ``vortex-life`` is out of the SDK contract. Copied HOME ``mcp.json``
    strips the IDE ``vortex-code`` entry so Cursor does not offer mcp_auth;
    this map is what adds the code server back.
    """
    bridge = resolve_mcp_bridge(source_repo)
    env = dict(_resolve_mcp_token_env(real_home=real_home))
    contract = (handoff_contract or "").strip().lower()
    if contract in _JOB_MCP_FILTER:
        env[ULG_MCP_CONTRACT_ENV] = contract
    if substrate_ctx is not None:
        env[CURSOR_SDK_DISPATCH_ID_ENV] = substrate_ctx.dispatch_id
        env[ULG_STEER_SPOOL_DIR_ENV] = str(steer_spool_dir())
        thread_id = substrate_ctx.thread_id
        if isinstance(thread_id, str) and thread_id.strip():
            env["ULG_DISPATCH_THREAD_ID"] = thread_id
        elif contract in _JOB_MCP_FILTER:
            # "" clears an inherited ULG_DISPATCH_THREAD_ID when config env
            # is merged over the parent. Deleting the key does not.
            env["ULG_DISPATCH_THREAD_ID"] = ""
    env[ULG_MCP_READ_ONLY_ENV] = "1" if read_only else ""
    return {
        _VORTEX_MCP_SERVER: StdioMcpServerConfig(
            command=sys.executable,
            args=[str(bridge)],
            env=dict(env) or None,
            cwd=str(source_repo.resolve()),
        )
    }


def build_agent_options(
    source_repo: Path,
    dispatch_workspace: Path,
    model: ModelSelection,
    *,
    workspace_root: Path,
    real_home: Path | str | None = None,
    substrate_ctx: SubstrateDispatchContext | None = None,
    state_root: Path | str | None = None,
    handoff_contract: str | None = None,
    api_key: str | None = None,
    sdk_mode: Literal["agent", "plan"] = "agent",
    read_only: bool = False,
) -> AgentOptions:
    """Full create_agent options for IDE-parity cursor-sdk dispatch.

    ``read_only`` removes SDK file-mutation tools from the toolset and arms the
    gateway MCP read-only allow-list via ``ULG_MCP_READ_ONLY``. Shell, webFetch
    and webSearch stay available (not restricted).
    """
    is_bare = (handoff_contract or "").strip().lower() == "bare"
    local = build_local_agent_options(
        dispatch_workspace,
        workspace_root=workspace_root,
        state_root=state_root,
        bare=is_bare,
    )
    local = merge_substrate_tools(local, substrate_ctx)
    return AgentOptions(
        agent_id=mint_local_agent_id(),
        model=model,
        api_key=api_key,
        mode=sdk_mode,
        local=local,
        mcp_servers=build_mcp_servers(
            source_repo,
            real_home=real_home,
            handoff_contract=handoff_contract,
            substrate_ctx=substrate_ctx,
            read_only=read_only,
        ),
        disallowed_tools=cursor_sdk_disallowed_tools(read_only=read_only),
    )
