"""On-behalf delivery paste-lane 422 retry (K115 fix_hint)."""

from __future__ import annotations

import json
from unittest.mock import AsyncMock

import pytest
from agent_bus_store.house_paste_lane_gate import house_paste_lane_refusal_detail
from claude_bundles.cdp_model_endpoint import CdpGenerateResult

from systems.frontier_consult.cdp_generate_worker import (
    PostOutcome,
    parse_paste_lane_retry_thread_id,
    paste_lane_422_fields_from_response_text,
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


def _production_paste_lane_422_response_text() -> str:
    detail = house_paste_lane_refusal_detail(
        house_thread_id="25831",
        paste_lane_thread_id="26135",
        subject_head="cdp",
    )
    return json.dumps({"detail": detail})


def _outcome_like_post_cdp_turn(*, status: int, body: str) -> PostOutcome:
    """Mirror ``post_cdp_turn`` error shaping: preview truncated, parse on full body."""
    preview = body[:300]
    paste_refusal = False
    paste_lane_id: str | None = None
    if status == 422:
        paste_refusal, paste_lane_id = paste_lane_422_fields_from_response_text(body)
    return PostOutcome(
        ok=False,
        http_status=status,
        detail_preview=preview,
        paste_lane_refusal=paste_refusal,
        paste_lane_retry_thread_id=paste_lane_id,
    )


def test_production_shaped_refusal_longer_than_preview_cap() -> None:
    """Regression B1: refusal JSON must not rely on ``detail_preview`` alone."""
    full = _production_paste_lane_422_response_text()
    assert len(full) > 300
    refusal, paste_id = paste_lane_422_fields_from_response_text(full)
    assert refusal is True
    assert paste_id == "26135"

    truncated_only = PostOutcome(ok=False, http_status=422, detail_preview=full[:300])
    assert parse_paste_lane_retry_thread_id(truncated_only) is None

    with_parsed_fields = PostOutcome(
        ok=False,
        http_status=422,
        detail_preview=full[:300],
        paste_lane_refusal=True,
        paste_lane_retry_thread_id=paste_id,
    )
    assert parse_paste_lane_retry_thread_id(with_parsed_fields) == "26135"


def test_parse_paste_lane_retry_thread_id_extracts_child() -> None:
    preview = _paste_lane_422_preview(paste_lane_thread_id="26135")
    out = parse_paste_lane_retry_thread_id(
        PostOutcome(ok=False, http_status=422, detail_preview=preview)
    )
    assert out == "26135"


def test_parse_paste_lane_retry_thread_id_none_without_lane() -> None:
    preview = _paste_lane_422_preview(paste_lane_thread_id=None)
    out = parse_paste_lane_retry_thread_id(
        PostOutcome(
            ok=False,
            http_status=422,
            detail_preview=preview,
            paste_lane_refusal=True,
            paste_lane_retry_thread_id=None,
        )
    )
    assert out is None


def test_parse_skips_non_422_and_other_422_codes() -> None:
    assert (
        parse_paste_lane_retry_thread_id(
            PostOutcome(ok=False, http_status=503, detail_preview="down")
        )
        is None
    )
    other = json.dumps({"detail": {"code": "wake_lane_invalid"}})
    assert (
        parse_paste_lane_retry_thread_id(
            PostOutcome(ok=False, http_status=422, detail_preview=other)
        )
        is None
    )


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


@pytest.mark.asyncio
async def test_post_cdp_turn_parses_production_shaped_422_paste_lane(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Production-shaped 422 body populates paste-lane fields before log preview."""
    from systems.frontier_consult import cdp_generate_worker as worker

    full = _production_paste_lane_422_response_text()
    assert len(full) > 300

    class _Resp:
        def __init__(self, status_code: int, text: str = "") -> None:
            self.status_code = status_code
            self.text = text

    class _Client:
        async def patch(self, _path: str, json: dict, headers: dict) -> _Resp:
            del json, headers
            return _Resp(200)

        async def post(self, _path: str, json: dict, headers: dict) -> _Resp:
            del json, headers
            return _Resp(422, full)

    class _CM:
        async def __aenter__(self) -> _Client:
            return _Client()

        async def __aexit__(self, *_args: object) -> None:
            return None

    monkeypatch.setenv("AGENT_BUS_TOKEN", "test-token")
    monkeypatch.setattr(worker, "make_async_client", lambda *_a, **_k: _CM())
    outcome = await worker.post_cdp_turn(
        thread_id="25831",
        to_agent="dispatch",
        subject="cdp reply",
        body="body",
        request_id="req-post-422",
        pointer_turn=1,
    )
    assert outcome.ok is False
    assert outcome.detail_preview == full[:300]
    assert outcome.paste_lane_refusal is True
    assert outcome.paste_lane_retry_thread_id == "26135"
    assert parse_paste_lane_retry_thread_id(outcome) == "26135"


@pytest.mark.asyncio
async def test_deliver_production_shaped_house_422_redirects_to_paste(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    full = _production_paste_lane_422_response_text()
    from systems.frontier_consult import cdp_generate_worker as worker
    from systems.frontier_consult import cdp_onbehalf_delivery as delivery
    from systems.frontier_consult.cdp_onbehalf_delivery import SidecarResult

    threads: list[str] = []

    class _Resp:
        def __init__(self, status_code: int, text: str = "ok") -> None:
            self.status_code = status_code
            self.text = text

    class _Client:
        async def patch(self, _path: str, json: dict, headers: dict) -> _Resp:
            del json, headers
            return _Resp(200)

        async def post(self, _path: str, json: dict, headers: dict) -> _Resp:
            del headers
            tid = str(json["thread"])
            threads.append(tid)
            if tid == "25831":
                return _Resp(422, full)
            assert tid == "26135"
            return _Resp(201)

    class _CM:
        async def __aenter__(self) -> _Client:
            return _Client()

        async def __aexit__(self, *_args: object) -> None:
            return None

    async def fake_sidecar(**_kwargs: object) -> SidecarResult:
        return SidecarResult(
            uri="cortex://notes/sidecar.md",
            sha256="a" * 64,
            body_chars=12,
        )

    monkeypatch.setenv("AGENT_BUS_TOKEN", "test-token")
    monkeypatch.setattr(delivery, "write_cdp_harvest_sidecar", fake_sidecar)
    monkeypatch.setattr(worker, "make_async_client", lambda *_a, **_k: _CM())
    monkeypatch.setattr(delivery.asyncio, "sleep", AsyncMock())

    ok = await deliver_cdp_result_turn(
        result=_ok_result(),
        thread_id="25831",
        to_agent="dispatch",
        request_id="req-prod-shape",
    )
    assert ok is True
    assert threads == ["25831", "26135"]


@pytest.mark.asyncio
async def test_failure_post_path_uses_production_shaped_paste_retry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    full = _production_paste_lane_422_response_text()
    from systems.frontier_consult import cdp_onbehalf_delivery as delivery

    threads: list[str] = []
    fail_result = CdpGenerateResult(
        ok=False,
        body="",
        execution_id="exec-fail-post",
        satellite_execution_id=None,
        prompt_uri="cortex://p.md",
        picker_model="opus",
        stall_stage="model_select_failed",
        error="model_not_in_ui",
    )

    async def fake_post(**kwargs: object) -> PostOutcome:
        tid = str(kwargs.get("thread_id"))
        threads.append(tid)
        if tid == "25831":
            return _outcome_like_post_cdp_turn(status=422, body=full)
        assert tid == "26135"
        return PostOutcome(ok=True, http_status=201)

    monkeypatch.setattr(
        "systems.frontier_consult.cdp_generate_worker.post_cdp_turn",
        fake_post,
    )
    monkeypatch.setattr(delivery.asyncio, "sleep", AsyncMock())

    ok = await deliver_cdp_result_turn(
        result=fail_result,
        thread_id="25831",
        to_agent="dispatch",
        request_id="req-fail-post",
    )
    assert ok is True
    assert threads == ["25831", "26135"]


@pytest.mark.asyncio
async def test_non_422_does_not_hit_paste_lane(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from systems.frontier_consult import cdp_onbehalf_delivery as delivery

    threads: list[str] = []
    sleep = AsyncMock()

    async def fake_post(**kwargs: object) -> PostOutcome:
        threads.append(str(kwargs.get("thread_id")))
        return PostOutcome(ok=False, http_status=503, detail_preview="down")

    monkeypatch.setattr(
        "systems.frontier_consult.cdp_generate_worker.post_cdp_turn",
        fake_post,
    )
    monkeypatch.setattr(delivery.asyncio, "sleep", sleep)

    fail_result = CdpGenerateResult(
        ok=False,
        body="",
        execution_id="exec-503",
        satellite_execution_id=None,
        prompt_uri="cortex://p.md",
        picker_model="opus",
        error="down",
    )
    ok = await deliver_cdp_result_turn(
        result=fail_result,
        thread_id="25831",
        to_agent="dispatch",
        request_id="req-503",
    )
    assert ok is False
    assert "26135" not in threads
    assert threads == ["25831", "25831", "25831"]
    assert sleep.await_count == 1


@pytest.mark.asyncio
async def test_outer_sleep_retry_skipped_after_paste_redirect(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Avoid house→paste→house→paste when paste lane already returned failure."""
    full = _production_paste_lane_422_response_text()
    from systems.frontier_consult import cdp_onbehalf_delivery as delivery
    from systems.frontier_consult.cdp_onbehalf_delivery import SidecarResult

    threads: list[str] = []
    sleep = AsyncMock()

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
            return _outcome_like_post_cdp_turn(status=422, body=full)
        return PostOutcome(ok=False, http_status=503, detail_preview="paste down")

    monkeypatch.setattr(delivery, "write_cdp_harvest_sidecar", fake_sidecar)
    monkeypatch.setattr(
        "systems.frontier_consult.cdp_generate_worker.post_cdp_turn",
        fake_post,
    )
    monkeypatch.setattr(delivery.asyncio, "sleep", sleep)

    ok = await deliver_cdp_result_turn(
        result=_ok_result(),
        thread_id="25831",
        to_agent="dispatch",
        request_id="req-no-double-paste",
    )
    assert ok is False
    assert threads == ["25831", "26135", "26135"]
    sleep.assert_not_awaited()
