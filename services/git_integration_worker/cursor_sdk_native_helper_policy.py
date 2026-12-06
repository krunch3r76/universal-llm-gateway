"""Native Task helper allow-set resolution and dispatch HOME hook wiring."""

from __future__ import annotations

import json
import os
import sys
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

from universal_logging import get_logger

from services.git_integration_worker.cursor_home import (
    STEER_NATIVE_HOOK_TESTED_SDK_VERSIONS,
    installed_cursor_sdk_version,
    operator_real_home,
)
from services.git_integration_worker.cursor_sdk_breadth_recon import (
    packet_owes_breadth_recon,
)
from services.git_integration_worker.cursor_sdk_run_limits import (
    extract_native_helper_allow_from_packet,
)

logger = get_logger(__name__)

if TYPE_CHECKING:
    from implement_admission.closeout_models import EffectsManifest

NATIVE_HELPER_SPOOL_DIR_ENV = "ULG_NATIVE_HELPER_SPOOL_DIR"
GIW_NATIVE_HELPER_ALLOWLIST: frozenset[str] = frozenset({"explore"})
_NATIVE_HELPER_HOOK_TIMEOUT_S = 5

NativeHelperEnforcement = Literal["enforced", "unenforced"]
CloseoutNativeHelperEnforcement = Literal["enforced", "unenforced", "not_invoked"]


@dataclass(frozen=True, slots=True)
class NativeHelperPolicy:
    allow_kinds: frozenset[str]
    enforcement: NativeHelperEnforcement

    def allows(self, kind: str | None) -> bool:
        normalized = (kind or "").strip().lower() or "unspecified"
        if normalized == "unspecified":
            return False
        return normalized in self.allow_kinds


def resolve_native_helper_enforcement() -> NativeHelperEnforcement:
    version = installed_cursor_sdk_version()
    script = native_helper_hook_script_path()
    if version not in STEER_NATIVE_HOOK_TESTED_SDK_VERSIONS:
        return "unenforced"
    if not script.is_file():
        logger.warning("native helper hook script absent at %s", script)
        return "unenforced"
    return "enforced"


def native_helper_hook_script_path() -> Path:
    return (
        Path(__file__).resolve().parents[2]
        / "scripts"
        / "cursor_sdk_native_helper_hook.py"
    )


def native_helper_hook_command() -> str:
    script = native_helper_hook_script_path()
    return f"{sys.executable} {script}"


def resolve_native_helper_policy(
    *,
    packet_text: str = "",
    contract: str | None = None,
    enforcement: NativeHelperEnforcement | None = None,
) -> NativeHelperPolicy:
    eff = enforcement or resolve_native_helper_enforcement()
    allow: set[str] = set()
    packet_allow = extract_native_helper_allow_from_packet(packet_text)
    for kind in packet_allow:
        if kind.lower() in GIW_NATIVE_HELPER_ALLOWLIST:
            allow.add(kind.lower())
    if packet_owes_breadth_recon(wrapper_text=packet_text, contract=contract or ""):
        allow.add("explore")
    return NativeHelperPolicy(allow_kinds=frozenset(allow), enforcement=eff)


def load_native_helper_policy_from_record(
    record_json: str | Mapping[str, Any] | None,
    *,
    packet_text: str = "",
    contract: str | None = None,
) -> NativeHelperPolicy:
    enforcement = resolve_native_helper_enforcement()
    blob: dict[str, Any] = {}
    if isinstance(record_json, str) and record_json.strip():
        try:
            parsed = json.loads(record_json)
            if isinstance(parsed, dict):
                raw = parsed.get("native_helper_policy")
                if isinstance(raw, dict):
                    blob = raw
        except json.JSONDecodeError:
            pass
    elif isinstance(record_json, Mapping):
        raw = record_json.get("native_helper_policy")
        if isinstance(raw, dict):
            blob = dict(raw)
    recorded_enforcement = blob.get("enforcement")
    if recorded_enforcement in {"enforced", "unenforced"}:
        enforcement = recorded_enforcement
    allow_raw = blob.get("allow_kinds") or []
    allow = {str(k).lower() for k in allow_raw if isinstance(k, str)}
    if allow:
        return NativeHelperPolicy(allow_kinds=frozenset(allow), enforcement=enforcement)
    return resolve_native_helper_policy(
        packet_text=packet_text,
        contract=contract,
        enforcement=enforcement,
    )


def native_helper_policy_record(policy: NativeHelperPolicy) -> dict[str, Any]:
    return {
        "allow_kinds": sorted(policy.allow_kinds),
        "enforcement": policy.enforcement,
    }


def native_helper_spool_dir() -> Path:
    raw = os.environ.get(NATIVE_HELPER_SPOOL_DIR_ENV, "").strip()
    if raw:
        return Path(raw).expanduser()
    return operator_real_home() / ".gateway" / "native-helper-spool"


def native_helper_attempts_path(dispatch_id: str) -> Path:
    base = native_helper_spool_dir()
    base.mkdir(parents=True, exist_ok=True)
    return base / f"{dispatch_id}.jsonl"


def _thread_id_for_dispatch(dispatch_id: str) -> str:
    if not dispatch_id or dispatch_id == "unknown":
        return "unknown"
    try:
        from services.git_integration_worker.cursor_dispatch_ledger import (
            CursorDispatchLedger,
        )

        with CursorDispatchLedger.instance()._connect() as conn:
            row = conn.execute(
                "SELECT thread_id FROM cursor_sdk_dispatches WHERE dispatch_id=?",
                (dispatch_id,),
            ).fetchone()
        if row is not None:
            tid = row["thread_id"]
            if tid is not None and str(tid).strip():
                return str(tid)
    except Exception:
        logger.debug(
            "native_helper_attempt: thread_id lookup failed for %s",
            dispatch_id,
            exc_info=True,
        )
    return "unknown"


def append_native_helper_attempt(
    dispatch_id: str,
    record: Mapping[str, Any],
) -> None:
    path = native_helper_attempts_path(dispatch_id)
    line = json.dumps(dict(record), separators=(",", ":")) + "\n"
    with path.open("a", encoding="utf-8") as handle:
        handle.write(line)


def harvest_native_helper_attempts(dispatch_id: str) -> list[dict[str, Any]]:
    path = native_helper_attempts_path(dispatch_id)
    if not path.is_file():
        return []
    out: list[dict[str, Any]] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        try:
            item = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(item, dict):
            out.append(item)
    return out


def _normalize_helper_kind(kind: str | None) -> str:
    return (kind or "").strip().lower() or "unspecified"


def _manifest_has_task_entries(manifest: EffectsManifest | None) -> bool:
    if manifest is None:
        return False
    from services.git_integration_worker.cursor_sdk_subagent_capture import (
        SUBAGENTS_SURFACE,
    )

    section = manifest.surfaces.get(SUBAGENTS_SURFACE)
    if section is None:
        return False
    for entry in section.entries:
        if (entry.op or "").strip().lower() == "task":
            return True
    return False


def resolve_closeout_native_helper_enforcement(
    *,
    policy_enforcement: NativeHelperEnforcement,
    attempts: list[dict[str, Any]],
    manifest: EffectsManifest | None = None,
) -> CloseoutNativeHelperEnforcement:
    """Report whether the native subagent guard actually stood on this dispatch.

    Returns ``unenforced`` when the resolved policy does not require the hook;
    nothing was expected to stand, so nothing is claimed.
    Returns ``not_invoked`` when the policy requires the hook, the effects
    manifest records at least one Task subagent entry, and the hook spool holds
    no row at all for this dispatch — a Task ran and no hook decision exists.
    Returns ``enforced`` when the policy requires the hook and either no Task
    subagent entry appears in the manifest, or at least one spool row exists.

    Known limit: the spool check is existence, not a per-attempt join. A
    dispatch where some Task attempts were decided and others were not still
    reports ``enforced``. Narrowing that needs a join key between manifest
    subagent entries and spool rows, which does not exist today.
    """
    if policy_enforcement != "enforced":
        return "unenforced"
    manifest_task = _manifest_has_task_entries(manifest)
    if manifest_task and not attempts:
        return "not_invoked"
    return "enforced"


def harvested_task_kinds(
    *,
    attempts: list[dict[str, Any]],
    manifest: EffectsManifest | None = None,
) -> set[str]:
    """Kinds from spool entries and subagents-surface Task effects (started/harvested)."""
    kinds: set[str] = set()
    for attempt in attempts:
        if attempt.get("denied"):
            continue
        kinds.add(_normalize_helper_kind(str(attempt.get("kind") or "")))
    if manifest is not None:
        from services.git_integration_worker.cursor_sdk_subagent_capture import (
            SUBAGENTS_SURFACE,
        )

        section = manifest.surfaces.get(SUBAGENTS_SURFACE)
        if section is not None:
            for entry in section.entries:
                if (entry.op or "").strip().lower() != "task":
                    continue
                if isinstance(entry.target, str) and entry.target.strip():
                    kinds.add(_normalize_helper_kind(entry.target))
                detail = entry.detail
                if isinstance(detail, dict):
                    st = detail.get("subagent_type")
                    if isinstance(st, str) and st.strip():
                        kinds.add(_normalize_helper_kind(st))
    return kinds


def detect_native_helper_breach_kinds(
    *,
    policy: NativeHelperPolicy,
    attempts: list[dict[str, Any]],
    manifest: EffectsManifest | None = None,
) -> frozenset[str]:
    if policy.enforcement != "enforced":
        return frozenset()
    kinds = harvested_task_kinds(attempts=attempts, manifest=manifest)
    return frozenset(k for k in kinds if not policy.allows(k))


def emit_native_helper_breaches_for_harvest(
    *,
    dispatch_id: str,
    thread_id: str,
    policy: NativeHelperPolicy,
    attempts: list[dict[str, Any]],
    manifest: EffectsManifest | None = None,
) -> frozenset[str]:
    """Emit ``frontier.sdk.native.helper.breach`` once per disallowed harvested kind."""
    breached = detect_native_helper_breach_kinds(
        policy=policy,
        attempts=attempts,
        manifest=manifest,
    )
    if not breached:
        return breached
    from services.git_integration_worker.cursor_sdk_run_limits_events import (
        emit_native_helper_breach,
    )

    for kind in sorted(breached):
        emit_native_helper_breach(
            dispatch_id=dispatch_id,
            thread_id=thread_id,
            kind=kind,
        )
    return breached


def emit_native_helper_denials_for_harvest(
    *,
    dispatch_id: str,
    thread_id: str,
    attempts: list[dict[str, Any]],
) -> int:
    """Emit ``frontier.sdk.native.helper.denied`` once per denied spool row."""
    from services.git_integration_worker.cursor_sdk_run_limits_events import (
        emit_native_helper_denied,
    )

    emitted = 0
    for row in attempts:
        if not row.get("denied"):
            continue
        emit_native_helper_denied(
            dispatch_id=dispatch_id,
            thread_id=thread_id,
            kind=_normalize_helper_kind(str(row.get("kind") or "")),
        )
        emitted += 1
    return emitted


def is_task_tool_name(tool_name: str) -> bool:
    return tool_name.strip().lower() in {"task"}


def _native_helper_hook_entry(command: str) -> dict[str, Any]:
    return {
        "command": command,
        "failClosed": True,
        "timeout": _NATIVE_HELPER_HOOK_TIMEOUT_S,
        # Matching is a case-sensitive JS RegExp over tool_name (preToolUse) and
        # subagent_type (subagentStart); no single matcher covers both — filter in script.
    }


def install_native_helper_hook(cursor_dir: Path, *, policy: NativeHelperPolicy) -> None:
    """Write preToolUse + subagentStart deny hook when enforcement is active."""
    command = native_helper_hook_command()
    path = cursor_dir / "hooks.json"
    if policy.enforcement != "enforced":
        _remove_native_helper_hook(path, command)
        return
    if not native_helper_hook_script_path().is_file():
        logger.warning("dispatch_home: native helper hook script absent")
        _remove_native_helper_hook(path, command)
        return
    data: dict[str, Any] = {"version": 1, "hooks": {}}
    if path.is_file():
        try:
            loaded = json.loads(path.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            loaded = None
        if isinstance(loaded, dict):
            data = loaded
    hooks = data.get("hooks")
    if not isinstance(hooks, dict):
        hooks = {}
    entry = _native_helper_hook_entry(command)
    for key in ("preToolUse", "subagentStart"):
        items = hooks.get(key)
        if not isinstance(items, list):
            items = []
        replaced = False
        updated: list[Any] = []
        for item in items:
            if isinstance(item, dict) and item.get("command") == command:
                updated.append(entry)
                replaced = True
            else:
                updated.append(item)
        if not replaced:
            updated.append(entry)
        hooks[key] = updated
    data["hooks"] = hooks
    data["version"] = data.get("version") or 1
    path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    policy_path = cursor_dir / "native_helper_policy.json"
    policy_path.write_text(
        json.dumps(native_helper_policy_record(policy), indent=2) + "\n",
        encoding="utf-8",
    )


def _remove_native_helper_hook(path: Path, command: str) -> None:
    if not path.is_file():
        return
    try:
        loaded = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return
    if not isinstance(loaded, dict):
        return
    hooks = loaded.get("hooks")
    if not isinstance(hooks, dict):
        return
    changed = False
    for key in ("preToolUse", "subagentStart"):
        items = hooks.get(key)
        if not isinstance(items, list):
            continue
        kept = [
            item
            for item in items
            if not (isinstance(item, dict) and item.get("command") == command)
        ]
        if len(kept) != len(items):
            hooks[key] = kept
            changed = True
    if not changed:
        return
    loaded["hooks"] = hooks
    path.write_text(json.dumps(loaded, indent=2) + "\n", encoding="utf-8")


__all__ = [
    "GIW_NATIVE_HELPER_ALLOWLIST",
    "NativeHelperPolicy",
    "append_native_helper_attempt",
    "detect_native_helper_breach_kinds",
    "emit_native_helper_breaches_for_harvest",
    "emit_native_helper_denials_for_harvest",
    "harvest_native_helper_attempts",
    "harvested_task_kinds",
    "install_native_helper_hook",
    "is_task_tool_name",
    "native_helper_hook_command",
    "native_helper_policy_record",
    "resolve_closeout_native_helper_enforcement",
    "resolve_native_helper_enforcement",
    "resolve_native_helper_policy",
]
