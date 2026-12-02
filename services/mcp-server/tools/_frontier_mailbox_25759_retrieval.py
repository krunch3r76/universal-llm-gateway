"""Mailbox 25759 admit preflight (retrieval + cursor-sdk lifecycle hard block)."""

from __future__ import annotations

import re
from collections.abc import Callable
from typing import Any
from urllib.parse import quote

_MAILBOX_25759 = "25759"
_MAILBOX_25759_RETRIEVAL_MESSAGE = (
    "dispatch_thread_id=25759 requires a retrieval-before-authoring report "
    "attached via a column-0 `retrieval_report: cortex://…` line on the "
    "prompt and/or cortex sidecar/packet body (contract=implement exempt)"
)
_MAILBOX_25759_TODO_MESSAGE = (
    "seat=cursor-sdk on dispatch_thread_id=25759 requires work_key=todo:<slug> "
    "naming an existing Cortex todo entity (contract=implement exempt)"
)
_MAILBOX_25759_RUNG_MESSAGE = (
    "seat=cursor-sdk on dispatch_thread_id=25759 requires a lifecycle rung: "
    "pass density_triage=… and/or a column-0 `lean_ladder_rung:` / "
    "`lifecycle_rung:` line on the prompt/sidecar/packet "
    "(contract=implement exempt)"
)

_RUNG_LINE_RE = re.compile(r"(?m)^(?:lean_ladder_rung|lifecycle_rung)\s*:\s*\S+")
_TODO_WORK_KEY_RE = re.compile(r"^todo:[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")


def _validation_error(
    message: str,
    field: str = "",
    *,
    code: str = "validation_error",
) -> dict[str, Any]:
    err: dict[str, Any] = {"code": code, "message": message}
    env: dict[str, Any] = {"error": err}
    if field:
        env["field"] = field
    return env


def _read_cortex_share_text(uri: str) -> str | None:
    """Return file text for ``cortex://`` *uri*, or ``None`` when missing."""
    raw = (uri or "").strip()
    if not raw.startswith("cortex://"):
        return None
    from implement_admission.closeout_helpers import cortex_files_root

    rel = raw.removeprefix("cortex://").lstrip("/")
    root = cortex_files_root().resolve()
    path = (root / rel).resolve()
    try:
        path.relative_to(root)
    except ValueError:
        return None
    if not path.is_file():
        return None
    return path.read_text(encoding="utf-8")


def _default_todo_exists(entity_id: str) -> bool:
    """True when cortex-api returns the todo entity (fail-closed on errors)."""
    from tools._cortex_relay import cx

    raw = cx("GET", f"/entities/{quote(entity_id, safe=':')}?intent=card")
    if not isinstance(raw, dict) or "error" in raw:
        return False
    return str(raw.get("entity_id") or raw.get("id") or "") == entity_id


def _collect_scan_bodies(
    *,
    prompt: str | None,
    sidecar_ref: str | None,
    packet_path: str | None,
    generation_options: dict[str, Any] | None,
) -> tuple[list[str], dict[str, Any] | None]:
    """Build bodies to scan; return ``(bodies, error)`` if a cortex ref is missing."""
    scan_bodies: list[str] = []
    if prompt:
        scan_bodies.append(prompt)

    if generation_options:
        gen_rr = generation_options.get("retrieval_report")
        if isinstance(gen_rr, str) and gen_rr.strip().startswith("cortex://"):
            scan_bodies.append(f"retrieval_report: {gen_rr.strip()}")

    for ref in (sidecar_ref, packet_path):
        if not ref or not str(ref).strip().startswith("cortex://"):
            continue
        text = _read_cortex_share_text(str(ref).strip())
        if text is None:
            return [], _validation_error(
                _MAILBOX_25759_RETRIEVAL_MESSAGE,
                field="retrieval_report",
                code="mailbox_25759_retrieval_report_required",
            )
        scan_bodies.append(text)
    return scan_bodies, None


def _has_retrieval_citation(scan_bodies: list[str]) -> bool:
    from claude_bundles.nested_cdp_prompt_gate import parse_retrieval_report_uri

    return any(parse_retrieval_report_uri(body) for body in scan_bodies)


def _has_lifecycle_rung(
    *,
    density_triage: str | None,
    scan_bodies: list[str],
) -> bool:
    if (density_triage or "").strip():
        return True
    return any(_RUNG_LINE_RE.search(body) for body in scan_bodies)


def require_mailbox_25759_retrieval_report(
    *,
    op: str,
    dispatch_thread_id: str,
    contract: str | None,
    prompt: str | None = None,
    sidecar_ref: str | None = None,
    packet_path: str | None = None,
    generation_options: dict[str, Any] | None = None,
    seat: str | None = None,
    work_key: str | None = None,
    density_triage: str | None = None,
    todo_exists: Callable[[str], bool] | None = None,
) -> dict[str, Any] | None:
    """Refuse mailbox 25759 ``op=generate`` without lifecycle preflight.

    ``contract=implement`` is exempt. All other generate contracts on thread
    ``25759`` require a retrieval-report citation.

    When ``seat=cursor-sdk``, additionally hard-block unless:
    - ``work_key`` is ``todo:<slug>`` naming an existing Cortex todo, and
    - a lifecycle rung is present (``density_triage`` and/or
      ``lean_ladder_rung:`` / ``lifecycle_rung:`` on authored bodies).
    """
    if op != "generate":
        return None
    if str(dispatch_thread_id or "").strip() != _MAILBOX_25759:
        return None
    wire = (contract or "").strip().lower()
    if wire == "implement":
        return None

    scan_bodies, missing_err = _collect_scan_bodies(
        prompt=prompt,
        sidecar_ref=sidecar_ref,
        packet_path=packet_path,
        generation_options=generation_options,
    )
    if missing_err is not None:
        return missing_err

    if not _has_retrieval_citation(scan_bodies):
        return _validation_error(
            _MAILBOX_25759_RETRIEVAL_MESSAGE,
            field="retrieval_report",
            code="mailbox_25759_retrieval_report_required",
        )

    if (seat or "").strip() != "cursor-sdk":
        return None

    key = (work_key or "").strip()
    if not _TODO_WORK_KEY_RE.match(key):
        return _validation_error(
            _MAILBOX_25759_TODO_MESSAGE,
            field="work_key",
            code="mailbox_25759_todo_required",
        )
    exists = todo_exists or _default_todo_exists
    if not exists(key):
        return _validation_error(
            _MAILBOX_25759_TODO_MESSAGE,
            field="work_key",
            code="mailbox_25759_todo_required",
        )

    if not _has_lifecycle_rung(density_triage=density_triage, scan_bodies=scan_bodies):
        return _validation_error(
            _MAILBOX_25759_RUNG_MESSAGE,
            field="density_triage",
            code="mailbox_25759_lifecycle_rung_required",
        )
    return None
