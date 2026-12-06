"""On-behalf delivery paste-lane 422 retry (K115 fix_hint) + routing invariant."""

from __future__ import annotations

import json
from typing import Any
from unittest.mock import AsyncMock

import pytest
from agent_bus_store.house_paste_lane_gate import (
    PASTE_LANE_REFUSED_CODE,
    house_paste_lane_refusal_detail,
)
from claude_bundles.cdp_model_endpoint import CdpGenerateResult

from systems.frontier_consult.cdp_generate_worker import (
    PostOutcome,
    parse_paste_lane_retry_thread_id,
    paste_lane_422_fields_from_response_text,
)
from systems.frontier_consult.cdp_onbehalf_delivery import deliver_cdp_result_turn
from systems.frontier_consult.cdp_onbehalf_route import OnbehalfDeliveryRoute
from systems.frontier_consult.test_cdp_generate import _ok_result

pytestmark = pytest.mark.offline

# f3082cc7 baseline (packet): house no-lane reposts house×3; degraded path missing
# redirect gate; delivery_failed still hits house; B3 leg probe stuck on completed.


def _patch_route_post(
    monkeypatch: pytest.MonkeyPatch,
    fake_post: Any,
) -> None:
    """Patch ``post_cdp_turn`` on the worker module (route resolves at call time)."""
    monkeypatch.setattr(
        "systems.frontier_consult.cdp_generate_worker.post_cdp_turn",
        fake_post,
    )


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
        house_thread_id="990001",
        paste_lane_thread_id="990002",
        subject_head="cdp",
    )
    return json.dumps({"detail": detail})


def _outcome_like_post_cdp_turn(*, status: int, body: str) -> PostOutcome:
    """Mirror ``post_cdp_turn`` error shaping: preview truncated, parse on full body."""
    preview = body[:300]
    paste_refusal = False
    paste_lane_id: str | None = None
    refusal_code: str | None = None
    refusal_message: str | None = None
    if status == 422:
        (
            paste_refusal,
            paste_lane_id,
            refusal_code,
            refusal_message,
        ) = paste_lane_422_fields_from_response_text(body)
    return PostOutcome(
        ok=False,
        http_status=status,
        detail_preview=preview,
        paste_lane_refusal=paste_refusal,
        paste_lane_retry_thread_id=paste_lane_id,
        refusal_code=refusal_code,
        refusal_message=refusal_message,
    )


def _install_post_recording(
    monkeypatch: pytest.MonkeyPatch,
) -> list[tuple[str, str]]:
    """Record ``(thread_id, body_kind)`` for each routed HTTP post (not blocked)."""
    calls: list[tuple[str, str]] = []
    _orig = OnbehalfDeliveryRoute.post

    async def _recording_post(
        self: OnbehalfDeliveryRoute,
        *,
        body_kind: str,
        **kwargs: Any,
    ) -> PostOutcome:
        prior = set(self._attempts.keys())
        out = await _orig(self, body_kind=body_kind, **kwargs)
        added = [key for key in self._attempts if key not in prior]
        if added:
            calls.extend(added)
        elif self.house_refused and self.paste_lane_id is None:
            calls.append((self.house_thread_id, f"blocked:{body_kind}"))
        return out

    monkeypatch.setattr(OnbehalfDeliveryRoute, "post", _recording_post)
    return calls


def test_production_shaped_refusal_longer_than_preview_cap() -> None:
    """Regression B1: refusal JSON must not rely on ``detail_preview`` alone."""
    full = _production_paste_lane_422_response_text()
    assert len(full) > 300
    refusal, paste_id, code, _msg = paste_lane_422_fields_from_response_text(full)
    assert refusal is True
    assert paste_id == "990002"
    assert code == PASTE_LANE_REFUSED_CODE

    truncated_only = PostOutcome(ok=False, http_status=422, detail_preview=full[:300])
    assert parse_paste_lane_retry_thread_id(truncated_only) is None

    with_parsed_fields = PostOutcome(
        ok=False,
        http_status=422,
        detail_preview=full[:300],
        paste_lane_refusal=True,
        paste_lane_retry_thread_id=paste_id,
    )
    assert parse_paste_lane_retry_thread_id(with_parsed_fields) == "990002"


def test_parse_paste_lane_retry_thread_id_extracts_child() -> None:
    preview = _paste_lane_422_preview(paste_lane_thread_id="990002")
    out = parse_paste_lane_retry_thread_id(
        PostOutcome(ok=False, http_status=422, detail_preview=preview)
    )
    assert out == "990002"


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

    calls = _install_post_recording(monkeypatch)

    async def fake_sidecar(**_kwargs: object) -> SidecarResult:
        return SidecarResult(
            uri="cortex://notes/sidecar.md",
            sha256="a" * 64,
            body_chars=12,
        )

    async def fake_post(**kwargs: object) -> PostOutcome:
        tid = str(kwargs.get("thread_id"))
        if tid == "990001":
            return _outcome_like_post_cdp_turn(
                status=422,
                body=_paste_lane_422_preview(paste_lane_thread_id="990002"),
            )
        assert tid == "990002"
        return PostOutcome(ok=True, http_status=201)

    monkeypatch.setattr(delivery, "write_cdp_harvest_sidecar", fake_sidecar)
    _patch_route_post(monkeypatch, fake_post)
    monkeypatch.setattr(delivery.asyncio, "sleep", AsyncMock())

    ok = await deliver_cdp_result_turn(
        result=_ok_result(),
        thread_id="990001",
        to_agent="dispatch",
        request_id="req-paste-retry",
    )
    assert ok is True
    assert calls == [("990001", "compact"), ("990002", "compact")]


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
        thread_id="990001",
        to_agent="dispatch",
        subject="cdp reply",
        body="body",
        request_id="req-post-422",
        pointer_turn=1,
    )
    assert outcome.ok is False
    assert outcome.detail_preview == full[:300]
    assert outcome.paste_lane_refusal is True
    assert outcome.paste_lane_retry_thread_id == "990002"
    assert parse_paste_lane_retry_thread_id(outcome) == "990002"


@pytest.mark.asyncio
async def test_deliver_production_shaped_house_422_redirects_to_paste(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    full = _production_paste_lane_422_response_text()
    from systems.frontier_consult import cdp_onbehalf_delivery as delivery
    from systems.frontier_consult.cdp_onbehalf_delivery import SidecarResult

    calls = _install_post_recording(monkeypatch)

    async def fake_sidecar(**_kwargs: object) -> SidecarResult:
        return SidecarResult(
            uri="cortex://notes/sidecar.md",
            sha256="a" * 64,
            body_chars=12,
        )

    monkeypatch.setattr(delivery, "write_cdp_harvest_sidecar", fake_sidecar)

    async def fake_post(**kwargs: object) -> PostOutcome:
        tid = str(kwargs.get("thread_id"))
        if tid == "990001":
            return _outcome_like_post_cdp_turn(status=422, body=full)
        assert tid == "990002"
        return PostOutcome(ok=True, http_status=201)

    _patch_route_post(monkeypatch, fake_post)
    monkeypatch.setattr(delivery.asyncio, "sleep", AsyncMock())

    ok = await deliver_cdp_result_turn(
        result=_ok_result(),
        thread_id="990001",
        to_agent="dispatch",
        request_id="req-prod-shape",
    )
    assert ok is True
    assert calls == [("990001", "compact"), ("990002", "compact")]


@pytest.mark.asyncio
async def test_failure_post_path_uses_production_shaped_paste_retry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    full = _production_paste_lane_422_response_text()
    from systems.frontier_consult import cdp_onbehalf_delivery as delivery

    calls = _install_post_recording(monkeypatch)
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
        if tid == "990001":
            return _outcome_like_post_cdp_turn(status=422, body=full)
        assert tid == "990002"
        return PostOutcome(ok=True, http_status=201)

    _patch_route_post(monkeypatch, fake_post)
    monkeypatch.setattr(delivery.asyncio, "sleep", AsyncMock())

    ok = await deliver_cdp_result_turn(
        result=fail_result,
        thread_id="990001",
        to_agent="dispatch",
        request_id="req-fail-post",
    )
    assert ok is True
    assert calls == [("990001", "result"), ("990002", "result")]


@pytest.mark.asyncio
async def test_non_422_does_not_hit_paste_lane(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from systems.frontier_consult import cdp_onbehalf_delivery as delivery

    calls = _install_post_recording(monkeypatch)
    sleep = AsyncMock()
    http_posts = 0

    async def fake_post(**_kwargs: object) -> PostOutcome:
        nonlocal http_posts
        http_posts += 1
        return PostOutcome(ok=False, http_status=503, detail_preview="down")

    _patch_route_post(monkeypatch, fake_post)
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
        thread_id="990001",
        to_agent="dispatch",
        request_id="req-503",
    )
    assert ok is False
    assert "990002" not in [c[0] for c in calls]
    assert http_posts == 3
    assert calls[0] == ("990001", "result")
    assert calls[-1] == ("990001", "delivery_failed")
    assert sleep.await_count == 1


@pytest.mark.asyncio
async def test_outer_sleep_retry_skipped_after_paste_redirect(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Avoid house→paste→house→paste when paste lane already returned failure."""
    full = _production_paste_lane_422_response_text()
    from systems.frontier_consult import cdp_onbehalf_delivery as delivery
    from systems.frontier_consult.cdp_onbehalf_delivery import SidecarResult

    calls = _install_post_recording(monkeypatch)
    sleep = AsyncMock()

    async def fake_sidecar(**_kwargs: object) -> SidecarResult:
        return SidecarResult(
            uri="cortex://notes/sidecar.md",
            sha256="a" * 64,
            body_chars=12,
        )

    async def fake_post(**kwargs: object) -> PostOutcome:
        tid = str(kwargs.get("thread_id"))
        if tid == "990001":
            return _outcome_like_post_cdp_turn(status=422, body=full)
        return PostOutcome(ok=False, http_status=503, detail_preview="paste down")

    monkeypatch.setattr(delivery, "write_cdp_harvest_sidecar", fake_sidecar)
    _patch_route_post(monkeypatch, fake_post)
    monkeypatch.setattr(delivery.asyncio, "sleep", sleep)

    ok = await deliver_cdp_result_turn(
        result=_ok_result(),
        thread_id="990001",
        to_agent="dispatch",
        request_id="req-no-double-paste",
    )
    assert ok is False
    assert calls == [
        ("990001", "compact"),
        ("990002", "compact"),
        ("990002", "delivery_failed"),
    ]
    sleep.assert_not_awaited()


@pytest.mark.asyncio
async def test_house_422_no_lane_single_post_and_visible_refusal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from systems.frontier_consult import cdp_onbehalf_delivery as delivery

    calls = _install_post_recording(monkeypatch)
    published: list[dict[str, object]] = []

    def _capture_publish(_cls: object, **kwargs: object) -> None:
        published.append(dict(kwargs))

    async def fake_sidecar(**_kwargs: object) -> None:
        return None

    body422 = _paste_lane_422_preview(paste_lane_thread_id=None)

    async def fake_post(**kwargs: object) -> PostOutcome:
        tid = str(kwargs.get("thread_id"))
        assert tid == "990001"
        return _outcome_like_post_cdp_turn(status=422, body=body422)

    monkeypatch.setattr(delivery, "write_cdp_harvest_sidecar", fake_sidecar)
    _patch_route_post(monkeypatch, fake_post)
    monkeypatch.setattr(
        "systems.frontier_consult.cdp_events.publish_cdp_kwargs",
        _capture_publish,
    )
    monkeypatch.setattr(delivery.asyncio, "sleep", AsyncMock())

    long_harvest = "x" * 850
    result = _ok_result()
    result = CdpGenerateResult(
        ok=result.ok,
        body=long_harvest,
        execution_id=result.execution_id,
        satellite_execution_id=result.satellite_execution_id,
        prompt_uri=result.prompt_uri,
        picker_model=result.picker_model,
        archive_uri=result.archive_uri,
        content_proof_uri=result.content_proof_uri,
        content_proof_sha256=result.content_proof_sha256,
    )

    ok = await deliver_cdp_result_turn(
        result=result,
        thread_id="990001",
        to_agent="dispatch",
        request_id="req-no-lane",
    )
    assert ok is False
    assert calls == [("990001", "degraded_full")]
    assert published
    err = str(published[0].get("error") or "")
    assert PASTE_LANE_REFUSED_CODE in err


@pytest.mark.asyncio
async def test_degraded_path_house_422_paste_503_bounded_then_delivery_failed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from systems.frontier_consult import cdp_onbehalf_delivery as delivery

    calls = _install_post_recording(monkeypatch)
    full = _production_paste_lane_422_response_text()

    async def fake_sidecar(**_kwargs: object) -> None:
        return None

    async def fake_post(**kwargs: object) -> PostOutcome:
        tid = str(kwargs.get("thread_id"))
        if tid == "990001":
            return _outcome_like_post_cdp_turn(status=422, body=full)
        return PostOutcome(ok=False, http_status=503, detail_preview="paste down")

    long_harvest = "y" * 926
    result = _ok_result()
    result = CdpGenerateResult(
        ok=result.ok,
        body=long_harvest,
        execution_id=result.execution_id,
        satellite_execution_id=result.satellite_execution_id,
        prompt_uri=result.prompt_uri,
        picker_model=result.picker_model,
        archive_uri=result.archive_uri,
        content_proof_uri=result.content_proof_uri,
        content_proof_sha256=result.content_proof_sha256,
    )

    monkeypatch.setattr(delivery, "write_cdp_harvest_sidecar", fake_sidecar)
    _patch_route_post(monkeypatch, fake_post)
    monkeypatch.setattr(delivery.asyncio, "sleep", AsyncMock())

    ok = await deliver_cdp_result_turn(
        result=result,
        thread_id="990001",
        to_agent="dispatch",
        request_id="req-degraded-503",
    )
    assert ok is False
    assert calls == [
        ("990001", "degraded_full"),
        ("990002", "degraded_full"),
        ("990002", "degraded_bounded"),
        ("990002", "delivery_failed"),
    ]


@pytest.mark.asyncio
async def test_delivery_failed_after_refusal_posts_paste_lane_only(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    full = _production_paste_lane_422_response_text()
    from systems.frontier_consult import cdp_onbehalf_delivery as delivery
    from systems.frontier_consult.cdp_onbehalf_delivery import SidecarResult

    calls = _install_post_recording(monkeypatch)

    async def fake_sidecar(**_kwargs: object) -> SidecarResult:
        return SidecarResult(
            uri="cortex://notes/sidecar.md",
            sha256="a" * 64,
            body_chars=12,
        )

    async def fake_post(**kwargs: object) -> PostOutcome:
        tid = str(kwargs.get("thread_id"))
        subject = str(kwargs.get("subject") or "")
        if tid == "990001":
            return _outcome_like_post_cdp_turn(status=422, body=full)
        assert tid == "990002"
        if subject.startswith("cdp DELIVERY FAILED"):
            return PostOutcome(ok=True, http_status=201)
        return PostOutcome(ok=False, http_status=503, detail_preview="down")

    monkeypatch.setattr(delivery, "write_cdp_harvest_sidecar", fake_sidecar)
    _patch_route_post(monkeypatch, fake_post)
    monkeypatch.setattr(delivery.asyncio, "sleep", AsyncMock())

    published: list[dict[str, object]] = []

    def _capture_publish(_cls: object, **kwargs: object) -> None:
        published.append(dict(kwargs))

    monkeypatch.setattr(
        "systems.frontier_consult.cdp_events.publish_cdp_kwargs",
        _capture_publish,
    )

    ok = await deliver_cdp_result_turn(
        result=_ok_result(),
        thread_id="990001",
        to_agent="dispatch",
        request_id="req-fail-on-paste",
    )
    assert ok is False
    assert published
    assert calls[0] == ("990001", "compact")
    assert calls[-1] == ("990002", "delivery_failed")
    tail = [c[0] for c in calls[1:] if c[1] != "blocked:delivery_failed"]
    assert "990001" not in tail


@pytest.mark.asyncio
async def test_non_house_thread_unchanged_by_paste_routing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Non-house threads keep 503 retries on the same thread (no paste redirect)."""
    from systems.frontier_consult import cdp_onbehalf_delivery as delivery

    calls = _install_post_recording(monkeypatch)

    async def fake_post(**kwargs: object) -> PostOutcome:
        return PostOutcome(ok=False, http_status=503, detail_preview="down")

    fail_result = CdpGenerateResult(
        ok=False,
        body="plain failure",
        execution_id="exec-other-thread",
        satellite_execution_id=None,
        prompt_uri="cortex://p.md",
        picker_model="opus",
        error="down",
    )
    _patch_route_post(monkeypatch, fake_post)
    monkeypatch.setattr(delivery.asyncio, "sleep", AsyncMock())

    ok = await deliver_cdp_result_turn(
        result=fail_result,
        thread_id="88001",
        to_agent="dispatch",
        request_id="req-non-house",
    )
    assert ok is False
    assert all(tid == "88001" for tid, _kind in calls)


@pytest.mark.asyncio
async def test_notice_only_success_returns_false_compact(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """B1 — DELIVERY FAILED notice ok does not count as harvest delivery."""
    from systems.frontier_consult import cdp_onbehalf_delivery as delivery
    from systems.frontier_consult.cdp_leg_status_route import build_leg_status_payload
    from systems.frontier_consult.cdp_onbehalf_delivery import SidecarResult

    calls = _install_post_recording(monkeypatch)
    published: list[dict[str, object]] = []

    def _capture_publish(_cls: object, **kwargs: object) -> None:
        published.append(dict(kwargs))

    async def fake_sidecar(**_kwargs: object) -> SidecarResult:
        return SidecarResult(
            uri="cortex://notes/sidecar.md",
            sha256="a" * 64,
            body_chars=12,
        )

    async def fake_post(**kwargs: object) -> PostOutcome:
        subject = str(kwargs.get("subject") or "")
        if subject.startswith("cdp DELIVERY FAILED"):
            return PostOutcome(ok=True, http_status=201)
        return PostOutcome(ok=False, http_status=503, detail_preview="down")

    exec_id = _ok_result().execution_id
    monkeypatch.setattr(delivery, "write_cdp_harvest_sidecar", fake_sidecar)
    _patch_route_post(monkeypatch, fake_post)
    monkeypatch.setattr(
        "systems.frontier_consult.cdp_events.publish_cdp_kwargs",
        _capture_publish,
    )
    monkeypatch.setattr(delivery.asyncio, "sleep", AsyncMock())

    ok = await deliver_cdp_result_turn(
        result=_ok_result(),
        thread_id="88002",
        to_agent="dispatch",
        request_id="req-b1-compact",
    )
    assert ok is False
    assert len(published) == 1
    assert published[0]["execution_id"] == exec_id

    from systems.frontier_consult.cdp_generate_inflight_ledger import (
        clear_inflight_ledger,
        mark_proof_emitted,
        upsert_inflight_leg,
    )

    clear_inflight_ledger()
    upsert_inflight_leg(
        execution_id=exec_id,
        request_id="req-b1-compact",
        thread_id="88002",
        pointer_turn=1,
        caller_agent="dispatch",
        prompt_uri="cortex://p.md",
        model_id="cdp/opus-5",
        max_wall_s=2400.0,
    )
    mark_proof_emitted(exec_id)

    from unittest.mock import patch

    with (
        patch(
            "systems.frontier_consult.cdp_leg_status_route.terminal_status_for_execution",
            return_value="completed",
        ),
        patch(
            "systems.frontier_consult.cdp_leg_status_route.delivery_failed_detail_for_execution",
            return_value=("onbehalf_post_failed", "down"),
        ),
    ):
        payload = build_leg_status_payload(exec_id)

    assert payload["terminal"] == "failed"
    assert payload["delivered"] is False
    assert calls == [
        ("88002", "compact"),
        ("88002", "delivery_failed"),
    ]


@pytest.mark.asyncio
async def test_notice_only_success_returns_false_degraded(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from systems.frontier_consult import cdp_onbehalf_delivery as delivery

    published: list[dict[str, object]] = []

    def _capture_publish(_cls: object, **kwargs: object) -> None:
        published.append(dict(kwargs))

    async def fake_sidecar(**_kwargs: object) -> None:
        return None

    async def fake_post(**kwargs: object) -> PostOutcome:
        subject = str(kwargs.get("subject") or "")
        if subject.startswith("cdp DELIVERY FAILED"):
            return PostOutcome(ok=True, http_status=201)
        if kwargs.get("allow_long_body"):
            return PostOutcome(ok=False, http_status=503, detail_preview="down")
        return PostOutcome(ok=False, http_status=503, detail_preview="down")

    long_harvest = "d" * 926
    result = _ok_result()
    result = CdpGenerateResult(
        ok=result.ok,
        body=long_harvest,
        execution_id="exec-b1-degraded",
        satellite_execution_id=result.satellite_execution_id,
        prompt_uri=result.prompt_uri,
        picker_model=result.picker_model,
        archive_uri=result.archive_uri,
        content_proof_uri=result.content_proof_uri,
        content_proof_sha256=result.content_proof_sha256,
    )

    monkeypatch.setattr(delivery, "write_cdp_harvest_sidecar", fake_sidecar)
    _patch_route_post(monkeypatch, fake_post)
    monkeypatch.setattr(
        "systems.frontier_consult.cdp_events.publish_cdp_kwargs",
        _capture_publish,
    )
    monkeypatch.setattr(delivery.asyncio, "sleep", AsyncMock())

    ok = await deliver_cdp_result_turn(
        result=result,
        thread_id="88003",
        to_agent="dispatch",
        request_id="req-b1-degraded",
    )
    assert ok is False
    assert len(published) == 1


@pytest.mark.asyncio
async def test_invalid_body_mode_notice_only_emits_delivery_failed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from typing import cast

    from bus_compact_pointer import BodyMode

    from systems.frontier_consult import cdp_onbehalf_delivery as delivery

    published: list[dict[str, object]] = []

    def _capture_publish(_cls: object, **kwargs: object) -> None:
        published.append(dict(kwargs))

    async def fake_post(**kwargs: object) -> PostOutcome:
        subject = str(kwargs.get("subject") or "")
        if subject.startswith("cdp DELIVERY FAILED"):
            return PostOutcome(ok=True, http_status=201)
        return PostOutcome(ok=False, http_status=500)

    _patch_route_post(monkeypatch, fake_post)
    monkeypatch.setattr(
        "systems.frontier_consult.cdp_events.publish_cdp_kwargs",
        _capture_publish,
    )
    monkeypatch.setattr(delivery.asyncio, "sleep", AsyncMock())

    ok = await deliver_cdp_result_turn(
        result=_ok_result(),
        thread_id="990001",
        to_agent="dispatch",
        request_id="req-b1-invalid-mode",
        body_mode=cast(BodyMode, "not_a_real_mode"),
    )
    assert ok is False
    assert len(published) == 1
    event = published[0]
    error = str(event["error"])
    assert error == "no_post_attempted: body_not_built body_mode='not_a_real_mode'"
    assert event["detail_preview"] == error
    assert event["http_status"] is None
    assert PASTE_LANE_REFUSED_CODE not in error


@pytest.mark.asyncio
async def test_invalid_body_mode_with_refused_notice_keeps_no_post_reason(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Nothing posted, then the house refuses the notice: both facts are reported."""
    from typing import cast

    from bus_compact_pointer import BodyMode

    from systems.frontier_consult import cdp_onbehalf_delivery as delivery

    calls = _install_post_recording(monkeypatch)
    published = _capture_delivery_failed(monkeypatch)
    body422 = _paste_lane_422_preview(paste_lane_thread_id=None)

    async def fake_post(**kwargs: object) -> PostOutcome:
        assert str(kwargs.get("thread_id")) == "990001"
        return _outcome_like_post_cdp_turn(status=422, body=body422)

    _patch_route_post(monkeypatch, fake_post)
    monkeypatch.setattr(delivery.asyncio, "sleep", AsyncMock())

    ok = await deliver_cdp_result_turn(
        result=_ok_result(),
        thread_id="990001",
        to_agent="dispatch",
        request_id="req-invalid-mode-refused-notice",
        body_mode=cast(BodyMode, "not_a_real_mode"),
    )
    assert ok is False
    assert calls == [("990001", "delivery_failed")]
    assert len(published) == 1
    event = published[0]
    assert event["http_status"] is None
    assert str(event["error"]) == (
        "no_post_attempted: body_not_built body_mode='not_a_real_mode'"
        f"; house_refusal={PASTE_LANE_REFUSED_CODE} paste_lane=none"
        "; notice_post_failed http_status=422"
    )


def _capture_delivery_failed(
    monkeypatch: pytest.MonkeyPatch,
) -> list[dict[str, object]]:
    """Capture ``cdp.generate.delivery_failed`` publish kwargs."""
    published: list[dict[str, object]] = []

    def _capture_publish(_cls: object, **kwargs: object) -> None:
        published.append(dict(kwargs))

    monkeypatch.setattr(
        "systems.frontier_consult.cdp_events.publish_cdp_kwargs",
        _capture_publish,
    )
    return published


def _fail_result(execution_id: str) -> CdpGenerateResult:
    return CdpGenerateResult(
        ok=False,
        body="",
        execution_id=execution_id,
        satellite_execution_id=None,
        prompt_uri="cortex://p.md",
        picker_model="opus",
        error="down",
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("result_ok", [True, False])
@pytest.mark.parametrize("notice_ok", [True, False])
async def test_house_422_then_paste_503_reports_the_paste_failure(
    monkeypatch: pytest.MonkeyPatch,
    result_ok: bool,
    notice_ok: bool,
) -> None:
    """The 503 that ended the attempt leads; the house refusal is context only."""
    from systems.frontier_consult import cdp_onbehalf_delivery as delivery
    from systems.frontier_consult.cdp_onbehalf_delivery import SidecarResult

    full = _production_paste_lane_422_response_text()
    calls = _install_post_recording(monkeypatch)
    published = _capture_delivery_failed(monkeypatch)

    async def fake_sidecar(**_kwargs: object) -> SidecarResult:
        return SidecarResult(
            uri="cortex://notes/sidecar.md",
            sha256="a" * 64,
            body_chars=12,
        )

    async def fake_post(**kwargs: object) -> PostOutcome:
        tid = str(kwargs.get("thread_id"))
        subject = str(kwargs.get("subject") or "")
        if tid == "990001":
            return _outcome_like_post_cdp_turn(status=422, body=full)
        assert tid == "990002"
        if notice_ok and subject.startswith("cdp DELIVERY FAILED"):
            return PostOutcome(ok=True, http_status=201)
        return PostOutcome(ok=False, http_status=503, detail_preview="paste down")

    monkeypatch.setattr(delivery, "write_cdp_harvest_sidecar", fake_sidecar)
    _patch_route_post(monkeypatch, fake_post)
    monkeypatch.setattr(delivery.asyncio, "sleep", AsyncMock())

    kind = "compact" if result_ok else "result"
    ok = await deliver_cdp_result_turn(
        result=_ok_result() if result_ok else _fail_result("exec-house-paste-503"),
        thread_id="990001",
        to_agent="dispatch",
        request_id="req-house-422-paste-503",
    )
    assert ok is False
    assert calls == [
        ("990001", kind),
        ("990002", kind),
        ("990002", "delivery_failed"),
    ]
    assert len(published) == 1
    event = published[0]
    assert event["http_status"] == 503
    assert event["detail_preview"] == "paste down"
    expected = f"paste down; house_refusal={PASTE_LANE_REFUSED_CODE} paste_lane=990002"
    if not notice_ok:
        expected += "; notice_post_failed http_status=503"
    assert str(event["error"]) == expected


@pytest.mark.asyncio
async def test_failed_notice_does_not_replace_the_result_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Result post 500, notice transport error: the event keeps the 500."""
    from systems.frontier_consult import cdp_onbehalf_delivery as delivery

    published = _capture_delivery_failed(monkeypatch)

    async def fake_post(**kwargs: object) -> PostOutcome:
        subject = str(kwargs.get("subject") or "")
        if subject.startswith("cdp DELIVERY FAILED"):
            return PostOutcome(ok=False, http_status=None, detail_preview="conn reset")
        return PostOutcome(ok=False, http_status=500, detail_preview="boom")

    _patch_route_post(monkeypatch, fake_post)
    monkeypatch.setattr(delivery.asyncio, "sleep", AsyncMock())

    ok = await deliver_cdp_result_turn(
        result=_fail_result("exec-notice-also-fails"),
        thread_id="990001",
        to_agent="dispatch",
        request_id="req-notice-also-fails",
    )
    assert ok is False
    assert len(published) == 1
    event = published[0]
    assert event["http_status"] == 500
    assert event["detail_preview"] == "boom"
    assert str(event["error"]) == "boom; notice_post_failed http_status=None"


@pytest.mark.asyncio
async def test_delivery_failed_error_bounded_for_oversized_refusal_message(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A 5000-char bus refusal message must not reach the event store whole."""
    from systems.frontier_consult import cdp_onbehalf_delivery as delivery

    published = _capture_delivery_failed(monkeypatch)
    body422 = json.dumps(
        {
            "detail": {
                "code": PASTE_LANE_REFUSED_CODE,
                "paste_lane_thread_id": None,
                "message": "m" * 5000,
            }
        }
    )

    async def fake_post(**kwargs: object) -> PostOutcome:
        assert str(kwargs.get("thread_id")) == "990001"
        return _outcome_like_post_cdp_turn(status=422, body=body422)

    _patch_route_post(monkeypatch, fake_post)
    monkeypatch.setattr(delivery.asyncio, "sleep", AsyncMock())

    ok = await deliver_cdp_result_turn(
        result=_fail_result("exec-oversized-refusal"),
        thread_id="990001",
        to_agent="dispatch",
        request_id="req-oversized-refusal",
    )
    assert ok is False
    assert len(published) == 1
    error = str(published[0]["error"])
    assert len(error) == delivery._EVENT_ERROR_MAX_CHARS == 300
    assert error.startswith(f"{PASTE_LANE_REFUSED_CODE}: mmm")
    assert error.endswith("…")


def test_delivery_failed_error_bound_cuts_the_reason_not_the_context() -> None:
    from systems.frontier_consult.cdp_onbehalf_delivery import (
        _delivery_failure_error,
    )

    route = OnbehalfDeliveryRoute(
        house_thread_id="990001",
        house_refused=True,
        paste_lane_id="990002",
        refusal_code=PASTE_LANE_REFUSED_CODE,
        refusal_message="m" * 5000,
    )
    error = _delivery_failure_error(
        route,
        PostOutcome(ok=False, http_status=503, detail_preview="p" * 300),
        fallback_stall="onbehalf_post_failed",
        notice=PostOutcome(ok=False, http_status=503, detail_preview="down"),
    )
    context = (
        f"; house_refusal={PASTE_LANE_REFUSED_CODE} paste_lane=990002"
        "; notice_post_failed http_status=503"
    )
    assert len(error) == 300
    assert error.endswith(context)
    assert error.startswith("p" * 100)
    assert "mmm" not in error


def test_delivery_failed_error_falls_back_to_stall_without_detail() -> None:
    from systems.frontier_consult.cdp_onbehalf_delivery import (
        _delivery_failure_error,
    )

    error = _delivery_failure_error(
        OnbehalfDeliveryRoute(house_thread_id="990001"),
        PostOutcome(ok=False, http_status=500),
        fallback_stall="onbehalf_post_failed",
    )
    assert error == "onbehalf_post_failed"


@pytest.mark.asyncio
async def test_live_bus_guard_fails_loud_through_post_cdp_turn(
    monkeypatch: pytest.MonkeyPatch,
    request: pytest.FixtureRequest,
) -> None:
    """An un-mocked post fails the test; ``except Exception`` cannot swallow it."""
    from systems.frontier_consult import cdp_generate_worker as worker

    guard = request.getfixturevalue("_block_live_agent_bus_http")
    monkeypatch.setenv("AGENT_BUS_TOKEN", "test-token")
    with pytest.raises(pytest.fail.Exception, match="Live agent-bus HTTP blocked"):
        await worker.post_cdp_turn(
            thread_id="990001",
            to_agent="dispatch",
            subject="cdp reply",
            body="body",
            request_id="req-guard",
        )
    assert len(guard.attempts) == 1
    # Teardown backstop: a recorded attempt fails even if the raise was swallowed.
    with pytest.raises(pytest.fail.Exception, match="attempted"):
        guard.verify()
    guard.attempts.clear()


def test_live_events_query_guard_fails_loud_through_except_exception(
    request: pytest.FixtureRequest,
) -> None:
    """``query_event_service`` catches ``Exception``; the block still fails."""
    from systems.frontier_consult.skill_suggest_durable_state import (
        query_event_service,
    )

    guard = request.getfixturevalue("_block_live_events_query")
    with pytest.raises(pytest.fail.Exception, match="Live events-query socket"):
        query_event_service(
            "signal-events",
            {"signal": "cdp.generate.proof", "execution_id": "exec-guard"},
        )
    assert len(guard.attempts) == 1
    with pytest.raises(pytest.fail.Exception, match="attempted"):
        guard.verify()
    guard.attempts.clear()


@pytest.mark.asyncio
async def test_live_cortex_api_guard_fails_loud_through_except_exception(
    request: pytest.FixtureRequest,
) -> None:
    """``write_cdp_harvest_sidecar`` catches ``Exception``; the block still fails."""
    from systems.frontier_consult.cdp_onbehalf_delivery import (
        write_cdp_harvest_sidecar,
    )

    guard = request.getfixturevalue("_block_live_cortex_api_writes")
    with pytest.raises(pytest.fail.Exception, match="Live cortex-api dispatch"):
        await write_cdp_harvest_sidecar(
            result=CdpGenerateResult(
                ok=True,
                body="harvest",
                execution_id="exec-guard",
                satellite_execution_id="sat-guard",
                prompt_uri="cortex://p.md",
                picker_model="fable-5",
            ),
            thread_id="990001",
            subject="cdp reply",
            content="harvest",
            oversized=False,
        )
    assert guard.attempts == ["thread_sidecar_write"]
    with pytest.raises(pytest.fail.Exception, match="attempted"):
        guard.verify()
    guard.attempts.clear()
