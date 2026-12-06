"""On-behalf delivery paste-lane 422 retry (K115 fix_hint)."""

from __future__ import annotations

import json
from unittest.mock import AsyncMock

import pytest

from systems.frontier_consult.cdp_generate_worker import (
    PostOutcome,
    parse_paste_lane_retry_thread_id,
)
from systems.frontier_consult.cdp_onbehalf_delivery import deliver_cdp_result_turn
from systems.frontier_consult.test_cdp_generate import _ok_result

pytestmark = pytest.mark.offline


def _paste_lane_422_preview(*, paste_lane_thread_id: str | None) -> str:
    return json.dumps(
        {
            "detail": {
                "code": "house_chat_turn_requires_paste_lane",
                "paste_lane_thread_id": paste_lane_thread_id,
            }
        }
    )


def test_parse_paste_lane_retry_thread_id_extracts_child() -> None:
    preview = _paste_lane_422_preview(paste_lane_thread_id="26135")
    out = parse_paste_lane_retry_thread_id(
        PostOutcome(ok=False, http_status=422, detail_preview=preview)
    )
    assert out == "26135"


def test_parse_paste_lane_retry_thread_id_none_without_lane() -> None:
    preview = _paste_lane_422_preview(paste_lane_thread_id=None)
    out = parse_paste_lane_retry_thread_id(
        PostOutcome(ok=False, http_status=422, detail_preview=preview)
    )
    assert out is None


@pytest.mark.asyncio
async def test_deliver_retries_once_to_paste_lane_thread(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """House 422 with paste_lane_thread_id -> single re-post to paste lane."""
    from systems.frontier_consult import cdp_onbehalf_delivery as delivery
    from systems.frontier_consult.cdp_onbehalf_delivery import SidecarResult

    threads: list[str] = []

    async def fake_sidecar(**_kwargs: object) -> SidecarResult:
        return SidecarResult(
            uri="cortex://notes/sidecar.md",
            sha256="a" * 64,
            body_chars=12,
        )

    async def fake_post(**kwargs: object) -> PostOutcome:
        tid = str(kwargs.get("thread_id"))
        threads.append(tid)
        if tid == "25831":
            return PostOutcome(
                ok=False,
                http_status=422,
                detail_preview=_paste_lane_422_preview(paste_lane_thread_id="26135"),
            )
        assert tid == "26135"
        return PostOutcome(ok=True, http_status=201)

    monkeypatch.setattr(delivery, "write_cdp_harvest_sidecar", fake_sidecar)
    monkeypatch.setattr(
        "systems.frontier_consult.cdp_generate_worker.post_cdp_turn",
        fake_post,
    )
    monkeypatch.setattr(delivery.asyncio, "sleep", AsyncMock())

    ok = await deliver_cdp_result_turn(
        result=_ok_result(),
        thread_id="25831",
        to_agent="dispatch",
        request_id="req-paste-retry",
    )
    assert ok is True
    assert threads == ["25831", "26135"]
