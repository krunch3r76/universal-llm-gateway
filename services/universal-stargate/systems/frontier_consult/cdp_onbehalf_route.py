"""Per-delivery on-behalf POST routing (house paste-lane K115 invariant)."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from agent_bus_store.house_paste_lane_gate import PASTE_LANE_REFUSED_CODE

from . import cdp_generate_worker as _cdp_generate_worker
from .cdp_generate_worker import PostOutcome


def _retryable_transport_or_5xx(outcome: PostOutcome) -> bool:
    if outcome.ok:
        return False
    if outcome.http_status is None:
        return True
    return outcome.http_status >= 500


@dataclass
class OnbehalfDeliveryRoute:
    """One result-turn: at most one house paste-lane refusal, then paste-only."""

    house_thread_id: str
    house_refused: bool = False
    paste_lane_id: str | None = None
    refusal_code: str | None = None
    refusal_message: str | None = None
    _attempts: dict[tuple[str, str], PostOutcome] = field(default_factory=dict)

    def house_closed(self) -> bool:
        """True after the house thread returned a paste-lane refusal (lane or not)."""
        return self.house_refused

    def _blocked_outcome(self) -> PostOutcome:
        preview = self.refusal_message or self.refusal_code or PASTE_LANE_REFUSED_CODE
        return PostOutcome(
            ok=False,
            http_status=422,
            detail_preview=preview[:300] if preview else None,
            paste_lane_refusal=True,
            paste_lane_retry_thread_id=None,
            paste_lane_redirect_attempted=True,
            refusal_code=self.refusal_code or PASTE_LANE_REFUSED_CODE,
            refusal_message=self.refusal_message,
        )

    def _record_house_refusal(self, outcome: PostOutcome) -> None:
        self.house_refused = True
        self.paste_lane_id = outcome.paste_lane_retry_thread_id
        self.refusal_code = outcome.refusal_code or PASTE_LANE_REFUSED_CODE
        self.refusal_message = outcome.refusal_message

    async def post(
        self,
        *,
        body_kind: str,
        to_agent: str,
        subject: str,
        body: str,
        request_id: str,
        pointer_turn: int,
        post_extra: dict[str, Any] | None = None,
        allow_repeat: bool = False,
    ) -> PostOutcome:
        """POST with routing; dedupe same (thread, body_kind) unless transport/5xx."""
        if self.house_refused and self.paste_lane_id is None:
            return self._blocked_outcome()

        extra = post_extra or {}

        async def _send(thread_id: str, kind: str) -> PostOutcome:
            key = (thread_id, kind)
            if key in self._attempts and not allow_repeat:
                prior = self._attempts[key]
                if not _retryable_transport_or_5xx(prior):
                    return prior
            outcome = await _cdp_generate_worker.post_cdp_turn(
                thread_id=thread_id,
                to_agent=to_agent,
                subject=subject,
                body=body,
                request_id=request_id,
                pointer_turn=pointer_turn,
                **extra,
            )
            self._attempts[key] = outcome
            return outcome

        if not self.house_refused:
            house_out = await _send(self.house_thread_id, body_kind)
            if house_out.ok or not house_out.paste_lane_refusal:
                return house_out
            self._record_house_refusal(house_out)
            if self.paste_lane_id is None:
                return house_out
            return await _send(self.paste_lane_id, body_kind)

        assert self.paste_lane_id is not None
        return await _send(self.paste_lane_id, body_kind)
