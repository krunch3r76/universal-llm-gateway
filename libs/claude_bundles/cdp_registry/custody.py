"""Pure custody decision (C0) and registration-pause errors for V6 registry rows.

Reads ``custody``, ``registration_readiness``, and ``verified_exit`` fields only.
Does not consult ``execution_state``, locks, clocks, or OS liveness.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from universal_protocol.errors import ProtocolError

_HEX64 = re.compile(r"^[0-9a-f]{64}$")
_CUSTODY_STATES = frozenset(
    {"owned", "transfer_pending", "cleanup_pending", "exited"}
)
_READINESS_VALUES = frozenset({"pending", "paused", "ready"})
_SCHEMA1_KEYS = (
    "schema",
    "registration_id",
    "job_authority",
    "job_id",
    "owner_binding_id",
    "owner_ref",
    "owner_epoch",
    "proof_digest",
    "admission_op_id",
    "request_fingerprint",
    "custody_state",
)

_RETAIN_REASONS = frozenset(
    {
        "state_unreadable",
        "exit_unverified",
        "registration_unresolved",
        "transfer_pending",
        "cleanup_pending",
        "custody_owned",
    }
)

_RETRYABLE_REASONS = frozenset(
    {
        "registration_unresolved",
        "transfer_pending",
        "cleanup_pending",
        "exit_unverified",
    }
)


@dataclass(frozen=True, slots=True)
class CustodyDecision:
    """Outcome of :func:`custody_decision` for one registry row snapshot."""

    retain: bool
    reason: str
    registration_id: str | None


def _registration_id_from_row(row: Mapping[str, Any]) -> str | None:
    raw = row.get("registration_id")
    if raw is None:
        return None
    text = str(raw)
    return text if text else None


def _is_non_empty_str(value: Any) -> bool:
    return isinstance(value, str) and value != ""


def _valid_nullable_proof_fields(custody: Mapping[str, Any]) -> bool:
    digest = custody["proof_digest"]
    if digest is not None:
        if not isinstance(digest, str) or not _HEX64.fullmatch(digest):
            return False
    admission = custody["admission_op_id"]
    if admission is not None and not _is_non_empty_str(admission):
        return False
    fingerprint = custody["request_fingerprint"]
    if fingerprint is not None:
        if not isinstance(fingerprint, str) or not fingerprint:
            return False
    return True


def _valid_schema1_custody(
    custody: Any, row_registration_id: str | None
) -> bool:
    """Return whether *custody* is a valid schema-1 record per packet P-C §3.1."""
    if not isinstance(custody, Mapping):
        return False
    for key in _SCHEMA1_KEYS:
        if key not in custody:
            return False
    schema = custody["schema"]
    if not isinstance(schema, int) or isinstance(schema, bool) or schema != 1:
        return False
    if row_registration_id is None:
        return False
    if str(custody["registration_id"]) != row_registration_id:
        return False
    for key in (
        "job_authority",
        "job_id",
        "owner_binding_id",
        "owner_ref",
    ):
        if not _is_non_empty_str(custody[key]):
            return False
    epoch = custody["owner_epoch"]
    if not isinstance(epoch, int) or isinstance(epoch, bool) or epoch < 1:
        return False
    if not _valid_nullable_proof_fields(custody):
        return False
    state = custody["custody_state"]
    if not isinstance(state, str) or state not in _CUSTODY_STATES:
        return False
    return True


def _verified_exit_matches(
    row: Mapping[str, Any], verified_exit: Any
) -> bool:
    """True when exited-state rule 2's exact child match holds."""
    if not isinstance(verified_exit, Mapping):
        return False
    cleanup_op_id = verified_exit.get("cleanup_op_id")
    if not _is_non_empty_str(cleanup_op_id):
        return False
    row_pid = row.get("chrome_pid")
    row_ticks = row.get("root_starttime_ticks")
    if not isinstance(row_pid, int) or isinstance(row_pid, bool):
        return False
    if not isinstance(row_ticks, int) or isinstance(row_ticks, bool):
        return False
    exit_pid = verified_exit.get("chrome_pid")
    exit_ticks = verified_exit.get("root_starttime_ticks")
    if not isinstance(exit_pid, int) or isinstance(exit_pid, bool):
        return False
    if not isinstance(exit_ticks, int) or isinstance(exit_ticks, bool):
        return False
    return exit_pid == row_pid and exit_ticks == row_ticks


_MISSING_READINESS = object()


def custody_decision(row: Mapping[str, Any]) -> CustodyDecision:
    """Evaluate C0 protection for one registry row (pure, no I/O).

    Apply rules 1–7 from packet P-C §3.2 in order; the first match wins.
    ``registration_id`` in the result is taken from the row only.
    """
    registration_id = _registration_id_from_row(row)
    readiness = row.get("registration_readiness", _MISSING_READINESS)
    readiness_unknown = readiness is not _MISSING_READINESS and (
        not isinstance(readiness, str) or readiness not in _READINESS_VALUES
    )

    custody = row.get("custody")

    if readiness_unknown:
        return CustodyDecision(True, "state_unreadable", registration_id)
    if custody is not None and not _valid_schema1_custody(custody, registration_id):
        return CustodyDecision(True, "state_unreadable", registration_id)

    if (
        custody is not None
        and _valid_schema1_custody(custody, registration_id)
        and custody["custody_state"] == "exited"
    ):
        if _verified_exit_matches(row, custody.get("verified_exit")):
            return CustodyDecision(False, "verified_exit", registration_id)
        return CustodyDecision(True, "exit_unverified", registration_id)

    if isinstance(readiness, str) and readiness in ("pending", "paused"):
        return CustodyDecision(True, "registration_unresolved", registration_id)

    if custody is not None and _valid_schema1_custody(custody, registration_id):
        state = custody["custody_state"]
        if state in ("transfer_pending", "cleanup_pending"):
            return CustodyDecision(True, state, registration_id)
        if state == "owned":
            return CustodyDecision(True, "custody_owned", registration_id)

    return CustodyDecision(False, "unprotected", registration_id)


class RegistrationPaused(ProtocolError):  # noqa: N818
    """Typed 409 refusal when a registry row is protected by C0 (ruling Q3)."""

    def __init__(self, *, registration_id: str, reason: str) -> None:
        if not isinstance(registration_id, str) or not registration_id:
            raise ValueError("registration_id must be a non-empty string")
        if not isinstance(reason, str) or reason not in _RETAIN_REASONS:
            raise ValueError(f"reason must be a retain reason, got {reason!r}")
        retryable = reason in _RETRYABLE_REASONS
        super().__init__(
            code="registration_paused",
            message="registration paused",
            source="rpc",
            retryable=retryable,
            data={"registration_id": registration_id, "reason": reason},
        )


__all__ = [
    "CustodyDecision",
    "RegistrationPaused",
    "custody_decision",
]
