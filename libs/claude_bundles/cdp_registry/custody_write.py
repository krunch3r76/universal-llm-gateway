"""Owner writer (W1) and verified-exit writer (W2) for registry custody rows.

W1 stamps a schema-1 ``custody`` record on a row in the same write that
publishes it ``active``. W2 is the only writer of ``custody_state="exited"``:
it records the exit of the exact child (pid plus start ticks) a row names, and
every route that stops, drops or overwrites a custody row calls it first.

Authority is the registry row under ``ports_lock``. Neither writer opens a
lock: W1 runs inside ``activate_allocating_row``'s acquisition and W2 inside
its caller's. The single transition W2 adds, ``owned`` to ``exited``, is
journaled as ``custody_exited`` before the caller persists the row. Recovery
from a crash between stop and write is the standing hygiene pass, which
records the exit of an already-dead exact child on its next run.
"""

from __future__ import annotations

import os
import time
import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from claude_bundles import cdp_lane
from claude_bundles import cdp_registry_store as _store

from .custody import custody_decision

EXIT_CONFIRM_S = 2.0
_CONFIRM_POLL_S = 0.05
JOB_AUTHORITIES = frozenset({"service_execution", "registry_cli"})

ChildState = Literal["alive", "exited", "unknown"]
ExitOutcome = Literal["not_custody", "exited", "retained"]


@dataclass(frozen=True, slots=True)
class CustodyJob:
    """The job a launch is done for; it becomes the row's recorded owner.

    ``job_authority`` names who issued the job: ``service_execution`` for a
    cdp_ask execution, ``registry_cli`` for an operator CLI invocation.
    A launch with no job (``None`` at the call site) stays uncustodied.

    Raises:
        ValueError: unknown authority, or an empty ``job_id``.
    """

    job_authority: str
    job_id: str

    def __post_init__(self) -> None:
        if self.job_authority not in JOB_AUTHORITIES:
            raise ValueError(
                f"job_authority must be one of {sorted(JOB_AUTHORITIES)}; "
                f"got {self.job_authority!r}"
            )
        if not isinstance(self.job_id, str) or not self.job_id:
            raise ValueError("job_id must be a non-empty string")

    @classmethod
    def registry_cli(cls) -> CustodyJob:
        """Return the job for this CLI process, keyed by its pid and start ticks."""
        pid = os.getpid()
        ticks = cdp_lane._read_starttime_ticks(pid)
        return cls("registry_cli", f"cli-{pid}-{ticks if ticks is not None else 0}")

    def to_row(self) -> dict[str, str]:
        """Return the ``custody_job`` mapping a reserved row carries until activation."""
        return {"job_authority": self.job_authority, "job_id": self.job_id}


def _is_exact_int(value: object) -> bool:
    return type(value) is int


def owned_custody_for_activation(row: Mapping[str, Any]) -> dict[str, Any] | None:
    """Build the W1 ``custody`` record for a row about to be published active.

    Returns None, so the row stays uncustodied, unless the row carries a
    ``custody_job`` and names an exact child: ``chrome_pid`` an int above 1
    and ``root_starttime_ticks`` a non-null int. The three proof fields are
    written null because Stage 1 issues no proof. The caller writes the
    result in the same ``write_active`` that sets ``active``.
    """
    job = row.get("custody_job")
    if not isinstance(job, Mapping):
        return None
    authority, job_id = job.get("job_authority"), job.get("job_id")
    if authority not in JOB_AUTHORITIES or not isinstance(job_id, str) or not job_id:
        return None
    pid, ticks = row.get("chrome_pid"), row.get("root_starttime_ticks")
    if not _is_exact_int(pid) or pid <= 1 or not _is_exact_int(ticks):
        return None
    holder = row.get("holder")
    registration_id = row.get("registration_id")
    if not isinstance(holder, str) or not holder or not registration_id:
        return None
    return {
        "schema": 1,
        "registration_id": str(registration_id),
        "job_authority": authority,
        "job_id": job_id,
        "owner_binding_id": uuid.uuid4().hex,
        "owner_epoch": 1,
        "owner_ref": holder,
        "proof_digest": None,
        "admission_op_id": None,
        "request_fingerprint": None,
        "custody_state": "owned",
    }


def owner_binding_of(row: Mapping[str, Any]) -> str | None:
    """Return the row's ``owner_binding_id`` for the minting caller's return value.

    Only the two W1 returns call this. Every other reader of a row leaves the
    binding on the row, because the ID plus the binding is the recovery bearer.
    """
    custody = row.get("custody")
    if not isinstance(custody, Mapping):
        return None
    binding = custody.get("owner_binding_id")
    return binding if isinstance(binding, str) and binding else None


def exact_child_state(
    pid: object, ticks: object, *, proc_root: Path | None = None
) -> ChildState:
    """Classify the exact child ``(pid, ticks)`` from ``/proc/<pid>/stat`` alone.

    The stat line is parsed after its last ``)``, so a ``comm`` holding spaces
    or parentheses cannot shift the fields. ``exited`` means the stat file is
    absent, the process is a zombie or dead (``Z``/``X``), or the pid now has
    other start ticks. ``alive`` means the same ticks on a running process.
    Anything unreadable or malformed is ``unknown``, which no caller treats
    as an exit.
    """
    if not _is_exact_int(pid) or pid <= 1 or not _is_exact_int(ticks):
        return "unknown"
    stat_path = Path(cdp_lane._proc_root(proc_root)) / str(pid) / "stat"
    try:
        text = stat_path.read_text()
    except FileNotFoundError:
        return "exited"
    except OSError:
        return "unknown"
    try:
        fields = text[text.rindex(")") + 1 :].split()
        state, live_ticks = fields[0], int(fields[19])
    except (ValueError, IndexError):
        return "unknown"
    if state in ("Z", "X"):
        return "exited"
    return "alive" if live_ticks == ticks else "exited"


def _stop_and_confirm(row: dict[str, Any], pid: int, ticks: int) -> ChildState:
    """Signal the row's child and wait, bounded, for its exact exit.

    With ``ULG_CDP_VERIFIED_STOP=0`` nothing is signalled: a custody row has
    no port-kill fallback. Any ``verified_stop`` result other than ``stopped``
    means no signal was delivered, so the child is reported alive at once.
    After a delivered signal the child is re-probed every 50 ms for at most
    ``EXIT_CONFIRM_S``; the stop's return string is never taken as an exit.
    """
    if os.environ.get("ULG_CDP_VERIFIED_STOP", "1") == "0":
        return "alive"
    if cdp_lane.verified_stop(row) != "stopped":
        return "alive"
    deadline = time.monotonic() + EXIT_CONFIRM_S
    while True:
        state = exact_child_state(pid, ticks)
        if state == "exited" or time.monotonic() >= deadline:
            return state
        time.sleep(_CONFIRM_POLL_S)


def settle_exact_exit(
    active: dict[str, Any], registration_id: str, *, stop: bool, site: str
) -> ExitOutcome:
    """Record the verified exit of a custody row's exact child (W2).

    The caller holds ``ports_lock``, passes the ``active`` it loaded in that
    acquisition, and calls this only after all of its own refusal guards have
    passed, so a refused cleanup signals nothing. This function opens no lock.

    Outcomes:
        ``not_custody``: the row has no ``custody``; nothing is probed and the
            caller's legacy path applies.
        ``exited``: the exact child is verified gone. Either the row already
            recorded it (no write), or this call set ``custody_state="exited"``
            and ``verified_exit`` on ``active[registration_id]`` in place and
            appended ``custody_exited``. The caller persists with its own
            ``write_active`` or pop.
        ``retained``: no exit was observed, or the row is protected for a
            reason other than ownership. Nothing was written; the caller must
            not drop, overwrite or null the row.

    ``stop=True`` signals a live child through ``verified_stop`` and confirms
    its exit; ``stop=False`` only probes. ``chrome_pid`` and the ticks stay on
    the row after exit so the custody decision can match them.

    Args:
        active: the caller's locked ``load_active()`` snapshot.
        registration_id: the row to settle.
        stop: whether a live child may be signalled.
        site: the calling route, recorded on the journal line.
    """
    row = active.get(registration_id)
    if not isinstance(row, dict) or row.get("custody") is None:
        return "not_custody"
    decision = custody_decision(row)
    if not decision.retain:
        return "exited"
    if decision.reason != "custody_owned":
        return "retained"
    pid, ticks = row.get("chrome_pid"), row.get("root_starttime_ticks")
    state = exact_child_state(pid, ticks)
    if state == "alive" and stop:
        state = _stop_and_confirm(row, pid, ticks)
    if state != "exited":
        return "retained"
    custody = row["custody"]
    cleanup_op_id = uuid.uuid4().hex
    _store.append_log(
        "custody_exited",
        {
            "registration_id": registration_id,
            "site": site,
            "cleanup_op_id": cleanup_op_id,
            "chrome_pid": pid,
            "root_starttime_ticks": ticks,
            "owner_binding_id": custody.get("owner_binding_id"),
        },
    )
    row["custody"] = {
        **custody,
        "custody_state": "exited",
        "verified_exit": {
            "cleanup_op_id": cleanup_op_id,
            "chrome_pid": pid,
            "root_starttime_ticks": ticks,
        },
    }
    return "exited"


__all__ = [
    "EXIT_CONFIRM_S",
    "JOB_AUTHORITIES",
    "ChildState",
    "CustodyJob",
    "ExitOutcome",
    "exact_child_state",
    "owned_custody_for_activation",
    "owner_binding_of",
    "settle_exact_exit",
]
