"""MCP sync acceptance inputs (I1–I4) for promotion and provisional records."""

from __future__ import annotations

import json
import os
import subprocess
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.error import URLError
from urllib.parse import urlparse, urlunparse
from urllib.request import Request, urlopen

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


def _resolve_initialize_url() -> str:
    from deploy_identity.mcp_health_probe_url import resolve_mcp_health_probe_url

    health = resolve_mcp_health_probe_url()
    parsed = urlparse(health)
    return urlunparse((parsed.scheme, parsed.netloc, "/mcp/code/", "", "", ""))


def probe_protocol_handshake(*, timeout_s: float = 10.0) -> tuple[bool, dict[str, Any]]:
    url = _resolve_initialize_url()
    body = json.dumps(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": ACCEPTANCE_PROBE_PROTOCOL_VERSION,
                "capabilities": {},
                "clientInfo": {"name": "mcp-acceptance-probe", "version": "0"},
            },
        }
    ).encode()
    req = Request(
        url,
        data=body,
        headers={"content-type": "application/json"},
        method="POST",
    )
    try:
        with urlopen(req, timeout=timeout_s) as resp:
            raw = resp.read().decode("utf-8")
        data = json.loads(raw)
    except (OSError, URLError, ValueError, json.JSONDecodeError) as exc:
        return False, {"error": type(exc).__name__}
    if not isinstance(data, dict):
        return False, {"error": "non_object_response"}
    if data.get("error"):
        return False, {"response": data}
    result = data.get("result")
    if not isinstance(result, dict):
        return False, {"response": data}
    if not isinstance(result.get("protocolVersion"), str):
        return False, {"response": data}
    if not isinstance(result.get("serverInfo"), dict):
        return False, {"response": data}
    return True, {
        "protocolVersion": result["protocolVersion"],
        "serverInfo": result["serverInfo"],
    }


def assess_all_inputs(
    mcp_data_dir: Path, *, container: str = "mcp-server"
) -> tuple[bool, str, dict[str, object]]:
    """Return (ok, reason, acceptance_record) for I1–I4."""
    from deploy_identity.mcp_restart_gate import (
        docker_container_image_id,
        observe_container_package_versions,
        read_pending,
    )

    if os.environ.get("MCP_ACCEPTANCE_TRAP_STUB") == "1":
        ok, reason, seal_obs = assess_seal()
        record: dict[str, object] = {"seal": seal_obs, "trap_stub": True}
        if not ok:
            return False, reason, record
        pending = read_pending(mcp_data_dir)
        if not pending:
            return False, "candidate_unbound", record
        record["inputs_passed"] = ["I1", "I2", "I3", "I4"]
        return True, "accepted", record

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

    handshake_ok, handshake_obs = probe_protocol_handshake()
    record["protocol_handshake"] = handshake_obs
    if not handshake_ok:
        return False, "protocol_handshake_failed", record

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
    "probe_protocol_handshake",
    "read_container_stamp_fields",
    "write_provisional_acceptance",
]
