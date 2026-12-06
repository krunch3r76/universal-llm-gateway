"""Resolve ``POST /v1/project-ask/reattach-house``: recover, wake or mint a seat.

The request names a purpose and, optionally, one registration to recover. The
order is fixed:

1. An explicit ``registration_id`` goes to ``cdp_registry.reattach`` and its
   answer is final. A refusal never falls back to a purpose pick or a mint.
2. Without an ID, a protected row of this purpose whose exact child is alive
   pauses the call. The caller is not given that row and nothing is minted.
3. Otherwise the first dormant row of this purpose that carries no custody is
   woken.
4. Otherwise a new seat is minted.

No execution owns a seat this route wakes or mints, so every registry call
passes ``job=None`` and those seats stay uncustodied.

Steps 2 to 4 read one ``load_active()`` snapshot without the ports lock, and
``register_lane`` takes that lock on its own. A row that becomes protected in
between yields a second seat for the purpose, never the loss of one.
"""

from __future__ import annotations

from typing import Any

from claude_bundles.cdp_registry.custody import RegistrationPaused, custody_decision
from pydantic import BaseModel, Field

SUBMIT_HOLDER = "cdp-model-endpoint"


class ReattachHouseRequest(BaseModel):
    """Body of ``POST /v1/project-ask/reattach-house``.

    ``registration_id`` asks for that one registration back.
    ``owner_binding_id`` is the binding its launch returned; an owned row is
    handed back only to a caller that presents it.
    """

    purpose: str = "ask"
    registration_id: str | None = None
    # The binding is a recovery credential: keep it out of ``repr`` and logs.
    owner_binding_id: str | None = Field(default=None, repr=False)


def _seat_body(seat: Any, *, reattached: bool) -> dict[str, object]:
    return {
        "ok": True,
        "registration_id": seat.registration_id,
        "cdp_url": seat.cdp_url,
        "reattached": reattached,
    }


def _row_holder(row: object) -> str:
    holder = row.get("holder") if isinstance(row, dict) else None
    return str(holder or "").strip() or SUBMIT_HOLDER


def resolve_reattach_house(req: ReattachHouseRequest) -> dict[str, object]:
    """Return the seat for *req*: the named one, a woken one, or a new one.

    The result is ``{ok, registration_id, cdp_url, reattached}``;
    ``reattached`` is false only for a newly minted seat.

    Raises:
        RegistrationPaused: the named row is protected and was not recovered,
            or no ID was given and a protected row of this purpose has a live
            exact child. The lowest such registration ID is reported.
        RegistryError: the named row is unknown, has exited, or was refused by
            the holder contract.
    """
    from claude_bundles import cdp_registry
    from claude_bundles import cdp_registry_store as store
    from claude_bundles.cdp_registry.lifecycle import exact_child_alive
    from claude_bundles.cdp_registry.models import STATUS_DORMANT

    purpose = (req.purpose or "").strip() or "ask"
    registration_id = (req.registration_id or "").strip()
    if registration_id:
        seat = cdp_registry.reattach(
            registration_id,
            holder=_row_holder(store.load_active().get(registration_id)),
            job=None,
            owner_binding_id=req.owner_binding_id,
        )
        return _seat_body(seat, reattached=True)

    rows = {
        rid: row
        for rid, row in store.load_active().items()
        if isinstance(row, dict) and str(row.get("purpose") or "") == purpose
    }
    decisions = {rid: custody_decision(row) for rid, row in rows.items()}
    live_protected = sorted(
        rid
        for rid, row in rows.items()
        if decisions[rid].retain and exact_child_alive(row)
    )
    if live_protected:
        first = live_protected[0]
        raise RegistrationPaused(registration_id=first, reason=decisions[first].reason)

    for rid, row in rows.items():
        if row.get("status") != STATUS_DORMANT:
            continue
        # Only a row without custody is woken here. A retained row is not this
        # caller's to take, and one with a verified exit is refused by reattach.
        if decisions[rid].reason != "unprotected":
            continue
        seat = cdp_registry.reattach(rid, holder=_row_holder(row), job=None)
        return _seat_body(seat, reattached=True)

    minted = cdp_registry.register_lane(holder=SUBMIT_HOLDER, purpose=purpose, job=None)
    return _seat_body(minted, reattached=False)


__all__ = ["SUBMIT_HOLDER", "ReattachHouseRequest", "resolve_reattach_house"]
