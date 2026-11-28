"""MCP sync acceptance inputs (I1–I4) for promotion and provisional records."""

from __future__ import annotations

import json
import subprocess
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

# Single literal for I4; server test asserts ProtocolEraMiddleware retains it.
ACCEPTANCE_PROBE_PROTOCOL_VERSION = "2025-11-25"

_FAILURE_EVENT = "mcp.restart.acceptance_failed"


def _parse_stamp_kv(raw: str) -> dict[str, str]:
    out: dict[str, str] = {}
    for line in raw.splitlines():
        if "=" not in line:
            continue
        key, _, value = line.partition("=")
        out[key.strip()] = value.strip()
    return out


def read_container_stamp_fields(container: str = "mcp-server") -> dict[str, str]:
    proc = subprocess.run(
        ["docker", "exec", container, "cat", "/app/.source_sync_stamp"],
        capture_output=True,
        check=False,
        timeout=30,
    )
    if proc.returncode != 0:
        return {}
    try:
        text = proc.stdout.decode("utf-8")
    except UnicodeError:
        return {}
    return _parse_stamp_kv(text)


def assess_seal() -> tuple[bool, str, dict[str, str]]:
    from deploy_identity.mcp_restart_gate import (
        fetch_mcp_health_code_version,
        read_container_stamp_sha,
    )

    stamp = (read_container_stamp_sha() or "").strip().lower()
    health = (fetch_mcp_health_code_version() or "").strip().lower()
    observed = {"stamp_sha": stamp, "health_code_version": health}
    if not stamp:
        return False, "stamp_missing", observed
    if not health:
        return False, "health_code_version_missing", observed
    if stamp != health:
        return False, "seal_mismatch", observed
    return True, "accepted", observed


def probe_protocol_in_container(
    *, container: str = "mcp-server", protocol_literal: str = ACCEPTANCE_PROBE_PROTOCOL_VERSION
) -> tuple[bool, dict[str, Any]]:
    """I4: static check that the probe literal is in the container protocol set."""
    _probe_script = (
        "import json\n"
        f"literal = {protocol_literal!r}\n"
        "try:\n"
        "    from dual_endpoint_http import COMMON_PROTOCOL_VERSIONS\n"
        "except ImportError:\n"
        "    print(json.dumps({'error': 'import_failed'}))\n"
        "    raise SystemExit(2)\n"
        "present = literal in COMMON_PROTOCOL_VERSIONS\n"
        "print(json.dumps({'present': present, 'supported': list(COMMON_PROTOCOL_VERSIONS)}))\n"
        "raise SystemExit(0 if present else 1)\n"
    )
    proc = subprocess.run(
        [
            "docker",
            "exec",
            "-e",
            "PYTHONPATH=/app/libs:/app/services/mcp-server",
            "-w",
            "/app/services/mcp-server",
            container,
            "python",
            "-c",
            _probe_script,
        ],
        capture_output=True,
        check=False,
        timeout=30,
    )
    if proc.returncode == 2:
        return False, {"error": "import_failed"}
    if proc.returncode not in (0, 1):
        return False, {"error": "docker_exec_failed", "returncode": proc.returncode}
    try:
        data = json.loads(proc.stdout.decode("utf-8"))
    except (UnicodeError, json.JSONDecodeError):
        return False, {"error": "bad_probe_output"}
    if not isinstance(data, dict):
        return False, {"error": "non_object_output"}
    return bool(data.get("present")), data


def assess_all_inputs(
    mcp_data_dir: Path, *, container: str = "mcp-server"
) -> tuple[bool, str, dict[str, object]]:
    """Return (ok, reason, acceptance_record) for I1–I4."""
    from deploy_identity.mcp_restart_gate import (
        docker_container_image_id,
        observe_container_package_versions,
        read_pending,
    )

    ok, reason, seal_obs = assess_seal()
    record: dict[str, object] = {
        "recorded_at": datetime.now(tz=UTC).isoformat(),
        "seal": seal_obs,
    }
    if not ok:
        return False, reason, record

    pending = read_pending(mcp_data_dir)
    image_id = (docker_container_image_id(container) or "").strip()
    stamp_fields = read_container_stamp_fields(container)
    binding: dict[str, str] = {
        "pending": pending or "",
        "container_image_id": image_id,
        "stamp_source_tree_sha": stamp_fields.get("source_tree_sha", ""),
        "stamp_image_id": stamp_fields.get("image_id", ""),
    }
    record["candidate_binding"] = binding
    if not pending:
        return False, "candidate_unbound", record
    if not image_id:
        return False, "candidate_unbound", record
    stamp_sha = stamp_fields.get("source_tree_sha", "").strip()
    stamp_img = stamp_fields.get("image_id", "").strip()
    if stamp_sha and stamp_sha != pending.strip():
        return False, "candidate_unbound", record
    if stamp_img and stamp_img != image_id:
        return False, "candidate_unbound", record

    versions = observe_container_package_versions(container)
    record["package_versions"] = dict(versions)
    if not versions.get("fastmcp") or not versions.get("mcp"):
        return False, "package_versions_unobserved", record

    protocol_ok, protocol_obs = probe_protocol_in_container(container=container)
    record["protocol_support"] = protocol_obs
    if not protocol_ok:
        return False, "protocol_support_failed", record

    record["inputs_passed"] = ["I1", "I2", "I3", "I4"]
    return True, "accepted", record


def emit_acceptance_failure(reason: str, payload: dict[str, object]) -> None:
    from deploy_identity.mcp_restart_events import emit_restart_event

    body = {"reason": reason, **payload}
    emit_restart_event(_FAILURE_EVENT, body)


def acceptance_record_path(mcp_data_dir: Path) -> Path:
    return mcp_data_dir / "last-healthy" / "provisional_acceptance.json"


def write_provisional_acceptance(mcp_data_dir: Path, record: dict[str, object]) -> None:
    path = acceptance_record_path(mcp_data_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(record, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )


__all__ = [
    "ACCEPTANCE_PROBE_PROTOCOL_VERSION",
    "assess_all_inputs",
    "assess_seal",
    "emit_acceptance_failure",
    "probe_protocol_in_container",
    "read_container_stamp_fields",
    "write_provisional_acceptance",
]
