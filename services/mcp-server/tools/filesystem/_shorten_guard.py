"""Refuse a silent shorter overwrite on ``fs`` op=write.

A create, or a replace whose UTF-8 byte length is at least the file's
current size, proceeds in place. A strictly shorter body is admitted only
by ``force=true`` (in-place, with an ack) or by ``stage=true`` then
``confirm=<token>`` (the original stays untouched until confirm).
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

from universal_logging import get_logger

logger = get_logger(__name__)

_DEFAULT_STAGE_ROOT = Path("/tmp/ulg-mcp-fs-write-stage")
_STAGE_ENV = "ULG_FS_WRITE_STAGE_DIR"

ShortenAction = Literal["proceed", "reject", "staged"]


@dataclass
class ShortenDecision:
    """What the write caller should do with *dest*."""

    action: ShortenAction
    reason: str = ""
    message: str = ""
    prior_bytes: int | None = None
    attempted_bytes: int | None = None
    body: dict[str, Any] = field(default_factory=dict)
    ack: dict[str, Any] = field(default_factory=dict)
    release_stage: bool = False
    expected_pre_image: str | None = None


def stage_root() -> Path:
    """Directory that holds staged bodies. Never the destination path."""
    raw = os.environ.get(_STAGE_ENV, "").strip()
    if raw:
        return Path(raw)
    return _DEFAULT_STAGE_ROOT


def release_stage(dest: Path) -> None:
    """Drop the staged body for *dest* after a confirmed replace."""
    slot = _slot_dir(dest)
    if slot.exists():
        shutil.rmtree(slot, ignore_errors=True)


def apply_shorten_policy(
    *,
    dest: Path,
    path_label: str,
    content: str,
    force: bool = False,
    stage: bool = False,
    confirm: str | None = None,
    prior_sha256: str | None = None,
) -> ShortenDecision:
    """Decide whether *content* may replace *dest*.

    ``force``, ``stage``, and ``confirm`` are mutually exclusive. ``stage``
    writes only under the stage root. ``confirm`` checks the token, the
    resent body, and the destination's current hash, then tells the caller
    to replace.

    Raises:
        ValueError: More than one of force, stage, and confirm was set.
    """
    confirm_token = (confirm or "").strip()
    selected = [
        name
        for name, on in (
            ("force", force),
            ("stage", stage),
            ("confirm", bool(confirm_token)),
        )
        if on
    ]
    if len(selected) > 1:
        raise ValueError(
            "force, stage, and confirm are mutually exclusive on fs write; "
            f"got {', '.join(selected)}"
        )
    prior_bytes = dest.stat().st_size if dest.is_file() else None
    attempted = len(content.encode("utf-8"))
    shortening = prior_bytes is not None and attempted < prior_bytes
    if confirm_token:
        return _confirm(
            dest=dest,
            path_label=path_label,
            content=content,
            confirm_token=confirm_token,
            prior_sha256=prior_sha256,
            prior_bytes=prior_bytes,
            attempted=attempted,
            shortening=shortening,
        )
    if stage:
        return _stage(
            dest=dest,
            path_label=path_label,
            content=content,
            prior_sha256=prior_sha256,
            prior_bytes=prior_bytes,
            attempted=attempted,
        )
    if shortening and not force:
        logger.info(
            "fs write shorten refused path=%s prior=%s attempted=%s",
            path_label,
            prior_bytes,
            attempted,
        )
        return ShortenDecision(
            action="reject",
            reason="write.shorten_refused",
            message=(
                f"Refusing to shorten {path_label!r}: {prior_bytes} bytes to "
                f"{attempted} bytes. Pass force=true to overwrite in place, "
                "or stage=true and then confirm=<confirm_token> so the "
                "original stays untouched until the second call."
            ),
            prior_bytes=prior_bytes,
            attempted_bytes=attempted,
        )
    ack: dict[str, Any] = {}
    if force:
        ack["force_ack"] = True
        if shortening:
            ack["truncation_ack"] = "force"
            ack["prior_bytes"] = prior_bytes
            ack["written_bytes"] = attempted
    return ShortenDecision(
        action="proceed",
        prior_bytes=prior_bytes,
        attempted_bytes=attempted,
        ack=ack,
    )


def _confirm(
    *,
    dest: Path,
    path_label: str,
    content: str,
    confirm_token: str,
    prior_sha256: str | None,
    prior_bytes: int | None,
    attempted: int,
    shortening: bool,
) -> ShortenDecision:
    meta = _read_meta(dest)
    if meta is None:
        return ShortenDecision(
            action="reject",
            reason="write.confirm_missing",
            message=(
                f"No staged write for {path_label!r}. Call stage=true first; "
                "the original was not modified."
            ),
            prior_bytes=prior_bytes,
            attempted_bytes=attempted,
        )
    if meta.get("dest") != str(dest.resolve()):
        return ShortenDecision(
            action="reject",
            reason="write.confirm_missing",
            message=(
                f"Staged write for {path_label!r} does not match this path. "
                "The original was not modified."
            ),
            prior_bytes=prior_bytes,
            attempted_bytes=attempted,
        )
    body = _read_body(dest)
    body_hash = hashlib.sha256(body).hexdigest() if body is not None else ""
    content_hash = hashlib.sha256(content.encode("utf-8")).hexdigest()
    staged_hash = str(meta.get("staged_sha256") or "")
    if body is None or body_hash != staged_hash or content_hash != staged_hash:
        return ShortenDecision(
            action="reject",
            reason="write.confirm_mismatch",
            message=(
                f"Confirm body for {path_label!r} does not match the staged "
                "bytes. The original was not modified."
            ),
            prior_bytes=prior_bytes,
            attempted_bytes=attempted,
        )
    if _bare_hex(confirm_token) != staged_hash:
        return ShortenDecision(
            action="reject",
            reason="write.confirm_token_mismatch",
            message=(
                f"confirm token for {path_label!r} does not match the staged "
                "write. The original was not modified."
            ),
            prior_bytes=prior_bytes,
            attempted_bytes=attempted,
        )
    if prior_sha256 != meta.get("prior_sha256"):
        return ShortenDecision(
            action="reject",
            reason="write.confirm_stale",
            message=(
                f"Refusing confirm for {path_label!r}: the original changed "
                "after stage. The original was not modified."
            ),
            prior_bytes=prior_bytes,
            attempted_bytes=attempted,
        )
    ack: dict[str, Any] = {"confirm_ack": True}
    if shortening:
        ack["truncation_ack"] = "confirm"
        ack["prior_bytes"] = prior_bytes
        ack["written_bytes"] = attempted
    return ShortenDecision(
        action="proceed",
        prior_bytes=prior_bytes,
        attempted_bytes=attempted,
        ack=ack,
        release_stage=True,
        expected_pre_image=prior_sha256,
    )


def _stage(
    *,
    dest: Path,
    path_label: str,
    content: str,
    prior_sha256: str | None,
    prior_bytes: int | None,
    attempted: int,
) -> ShortenDecision:
    data = content.encode("utf-8")
    token = hashlib.sha256(data).hexdigest()
    slot = _slot_dir(dest)
    meta = {
        "dest": str(dest.resolve()),
        "prior_sha256": prior_sha256,
        "prior_bytes": prior_bytes,
        "staged_sha256": token,
        "staged_bytes": attempted,
    }
    try:
        _write_bytes(slot / "body", data)
        _write_bytes(slot / "meta.json", json.dumps(meta).encode("utf-8"))
    except Exception:
        shutil.rmtree(slot, ignore_errors=True)
        raise
    logger.info(
        "fs write staged path=%s token=%s prior=%s attempted=%s",
        path_label,
        token,
        prior_bytes,
        attempted,
    )
    return ShortenDecision(
        action="staged",
        prior_bytes=prior_bytes,
        attempted_bytes=attempted,
        body={
            "status": "staged",
            "confirm_token": token,
            "staged_bytes": attempted,
            "prior_bytes": prior_bytes,
            "original_intact": True,
        },
    )


def _slot_dir(dest: Path) -> Path:
    key = hashlib.sha256(str(dest.resolve()).encode("utf-8")).hexdigest()
    return stage_root() / key


def _write_bytes(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_bytes(data)
    os.replace(tmp, path)


def _read_meta(dest: Path) -> dict[str, Any] | None:
    path = _slot_dir(dest) / "meta.json"
    if not path.is_file():
        return None
    try:
        loaded = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(loaded, dict):
        return None
    return loaded


def _read_body(dest: Path) -> bytes | None:
    path = _slot_dir(dest) / "body"
    if not path.is_file():
        return None
    return path.read_bytes()


def _bare_hex(token: str) -> str:
    text = token.strip()
    if text.lower().startswith("sha256:"):
        text = text.split(":", 1)[1]
    return text.strip().lower()
