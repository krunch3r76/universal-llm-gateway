"""Mailbox 25759 retrieval-report intake gate (extracted for SLOC)."""

from __future__ import annotations

from typing import Any

_MAILBOX_25759 = "25759"
_MAILBOX_25759_RETRIEVAL_MESSAGE = (
    "dispatch_thread_id=25759 requires a retrieval-before-authoring report "
    "attached via a column-0 `retrieval_report: cortex://…` line on the "
    "prompt and/or cortex sidecar/packet body (contract=implement exempt)"
)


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


def require_mailbox_25759_retrieval_report(
    *,
    op: str,
    dispatch_thread_id: str,
    contract: str | None,
    prompt: str | None = None,
    sidecar_ref: str | None = None,
    packet_path: str | None = None,
    generation_options: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    """Refuse mailbox 25759 ``op=generate`` without a retrieval report citation.

    ``contract=implement`` is exempt. All other generate contracts on thread
    ``25759`` require a line-anchored ``retrieval_report: cortex://…`` on the
    prompt and/or in cortex-resolved ``sidecar_ref`` / ``packet_path`` bodies.
    Optional ``generation_options.retrieval_report`` (``cortex://`` URI string)
    counts as an attached citation.
    """
    if op != "generate":
        return None
    if str(dispatch_thread_id or "").strip() != _MAILBOX_25759:
        return None
    wire = (contract or "").strip().lower()
    if wire == "implement":
        return None

    from claude_bundles.nested_cdp_prompt_gate import parse_retrieval_report_uri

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
            return _validation_error(
                _MAILBOX_25759_RETRIEVAL_MESSAGE,
                field="retrieval_report",
                code="mailbox_25759_retrieval_report_required",
            )
        scan_bodies.append(text)

    for body in scan_bodies:
        if parse_retrieval_report_uri(body):
            return None

    return _validation_error(
        _MAILBOX_25759_RETRIEVAL_MESSAGE,
        field="retrieval_report",
        code="mailbox_25759_retrieval_report_required",
    )
