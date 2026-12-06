"""Read-only view of registry custody for ``GET /v1/cse-session/custody``.

Each registry row is shown with the custody decision computed from that row,
so a caller can see which browsers are retained and why. The view is a pure
projection of one ``load_active()`` read: it takes no lock, reads no
``/proc``, uses no clock, writes nothing and emits no event. ``chrome_pid``
and ``root_starttime_ticks`` are shown so liveness can be checked elsewhere.

The models are allow-lists. The owner binding and the three proof fields
(``owner_binding_id``, ``proof_digest``, ``admission_op_id``,
``request_fingerprint``) are never copied out of a row.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from claude_bundles.cdp_registry.custody import custody_decision
from pydantic import BaseModel, ConfigDict, Field
from universal_protocol.errors import ProtocolError

CUSTODY_SOURCE = "registry.active"


class CustodyVerifiedExit(BaseModel):
    """The recorded exit of a row's exact child."""

    cleanup_op_id: str | None = None
    chrome_pid: int | None = None
    root_starttime_ticks: int | None = None


class CustodyRecord(BaseModel):
    """The readable part of a row's schema-1 ``custody`` record."""

    model_config = ConfigDict(populate_by_name=True)

    schema_version: int = Field(alias="schema")
    job_authority: str
    job_id: str
    owner_epoch: int
    owner_ref: str
    custody_state: str
    verified_exit: CustodyVerifiedExit | None = None


class CustodyRow(BaseModel):
    """One registry row with its custody decision.

    ``retain`` and ``reason`` are ``custody_decision`` of the row. ``custody``
    is null for a row without custody and for a row the decision could not
    read (reason ``state_unreadable``). A field that is absent from the row,
    or is not of its declared type, is null.
    """

    registration_id: str
    status: str | None = None
    purpose: str | None = None
    holder: str | None = None
    chrome_pid: int | None = None
    root_starttime_ticks: int | None = None
    registration_readiness: str | None = None
    retain: bool
    reason: str
    custody: CustodyRecord | None = None


class CustodyCounts(BaseModel):
    """Row totals by decision."""

    retain: int
    not_retained: int
    by_reason: dict[str, int]


class CustodyListResponse(BaseModel):
    """Every registry row, sorted by registration ID."""

    source: str = CUSTODY_SOURCE
    rows: list[CustodyRow]
    counts: CustodyCounts


class CustodyNotFound(BaseModel):
    """The 404 body for an unknown registration ID."""

    code: str
    message: str
    source: str
    retryable: bool
    data: dict[str, str]


def _str_or_none(value: object) -> str | None:
    return value if isinstance(value, str) else None


def _int_or_none(value: object) -> int | None:
    return value if type(value) is int else None


def _verified_exit(value: object) -> CustodyVerifiedExit | None:
    if not isinstance(value, Mapping):
        return None
    return CustodyVerifiedExit(
        cleanup_op_id=_str_or_none(value.get("cleanup_op_id")),
        chrome_pid=_int_or_none(value.get("chrome_pid")),
        root_starttime_ticks=_int_or_none(value.get("root_starttime_ticks")),
    )


def _custody_record(custody: object, reason: str) -> CustodyRecord | None:
    # Any decision other than ``state_unreadable`` means the record, when
    # present, passed the schema-1 check, so the typed fields below hold.
    if reason == "state_unreadable" or not isinstance(custody, Mapping):
        return None
    return CustodyRecord(
        schema=custody["schema"],
        job_authority=custody["job_authority"],
        job_id=custody["job_id"],
        owner_epoch=custody["owner_epoch"],
        owner_ref=custody["owner_ref"],
        custody_state=custody["custody_state"],
        verified_exit=_verified_exit(custody.get("verified_exit")),
    )


def project_custody_row(registration_id: str, row: object) -> CustodyRow:
    """Return the readable view of one registry row.

    A stored value that is not a mapping cannot be decided on; it is shown as
    retained with reason ``state_unreadable`` and every other field null.
    """
    if not isinstance(row, Mapping):
        return CustodyRow(
            registration_id=registration_id, retain=True, reason="state_unreadable"
        )
    decision = custody_decision(row)
    return CustodyRow(
        registration_id=registration_id,
        status=_str_or_none(row.get("status")),
        purpose=_str_or_none(row.get("purpose")),
        holder=_str_or_none(row.get("holder")),
        chrome_pid=_int_or_none(row.get("chrome_pid")),
        root_starttime_ticks=_int_or_none(row.get("root_starttime_ticks")),
        registration_readiness=_str_or_none(row.get("registration_readiness")),
        retain=decision.retain,
        reason=decision.reason,
        custody=_custody_record(row.get("custody"), decision.reason),
    )


def _load_rows() -> dict[str, Any]:
    from claude_bundles import cdp_registry_store as store

    return store.load_active()


def custody_list() -> CustodyListResponse:
    """Return every registry row with its decision, plus totals."""
    active = _load_rows()
    rows = [project_custody_row(str(rid), active[rid]) for rid in sorted(active)]
    by_reason: dict[str, int] = {}
    for row in rows:
        by_reason[row.reason] = by_reason.get(row.reason, 0) + 1
    retained = sum(1 for row in rows if row.retain)
    return CustodyListResponse(
        rows=rows,
        counts=CustodyCounts(
            retain=retained,
            not_retained=len(rows) - retained,
            by_reason=dict(sorted(by_reason.items())),
        ),
    )


def custody_row(registration_id: str) -> CustodyRow | None:
    """Return one row's view, or None when the ID is not in the registry."""
    active = _load_rows()
    if registration_id not in active:
        return None
    return project_custody_row(registration_id, active[registration_id])


def custody_not_found(registration_id: str) -> dict[str, Any]:
    """Return the 404 body for an unknown registration ID."""
    return ProtocolError(
        code="registration_not_found",
        message=f"unknown registration_id: {registration_id!r}",
        source="rpc",
        retryable=False,
        data={"registration_id": registration_id},
    ).to_dict()


__all__ = [
    "CUSTODY_SOURCE",
    "CustodyCounts",
    "CustodyListResponse",
    "CustodyNotFound",
    "CustodyRecord",
    "CustodyRow",
    "CustodyVerifiedExit",
    "custody_list",
    "custody_not_found",
    "custody_row",
    "project_custody_row",
]
